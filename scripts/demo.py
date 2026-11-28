"""Run a real disposable Git/worktree/SQLite workflow using only the standard library."""

import json
from pathlib import Path
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dispatcher.db import Error
from dispatcher.gitops import git
from dispatcher.integration import integrate
from dispatcher.lifecycle import Hub


def main():
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    root = Path(tempfile.mkdtemp(prefix="agent-config-demo-")).resolve()
    repo = root / "repo"
    repo.mkdir()
    git(repo, "init", "-b", "main")
    git(repo, "config", "user.name", "Agent Config Demo")
    git(repo, "config", "user.email", "demo@example.invalid")
    (repo / "test.json").write_text('{"environment":"test"}\n', encoding="utf-8")
    git(repo, "add", "test.json")
    git(repo, "commit", "-m", "Initialize demo test configuration")
    executor = ("from pathlib import Path;import subprocess;"
                "Path('hello.txt').write_bytes(b'hello\\n');"
                "subprocess.run(['git','add','hello.txt'],check=True);"
                "subprocess.run(['git','commit','-m','Add greeting'],check=True)")
    config = {"goal": "Deliver a greeting without network access", "repo": str(repo), "integration_branch": "main",
              "allowed_roots": [str(root / "worktrees")], "test_configs": ["test.json"], "lock_files": [],
              "total_timeout": 60, "requirements": [{"id": "R1", "text": "Deliver hello", "approval_ref": "demo approval"}],
              "milestones": [{"id": "M1", "description": "Greeting"}],
              "executors": {"demo": {"argv": [sys.executable, "-c", executor], "timeout": 10}},
              "checks": {"unit": {"argv": [sys.executable, "-c", "from pathlib import Path;assert Path('hello.txt').read_bytes()==b'hello\\n'"], "timeout": 10}}}
    hub = Hub(root / "state", "demo", initialize=True)
    hub.init_project(config)
    template = Path(__file__).resolve().parent.parent / "templates" / "task-card.example.json"
    hub.draft_card("T1", json.loads(template.read_text(encoding="utf-8")), str(root / "worktrees" / "T1"))
    hub.freeze_card("T1", "HEAD")
    hub.checkpoint("T1", "dispatch", {"why_now": "M1", "dependencies": "none", "verification": "unit + review"})
    run = None
    try:
        run = hub.start_run("T1", "demo")["run_id"]
        end = time.monotonic() + 15
        while time.monotonic() < end:
            r = next(x for x in hub.status()["runs"] if x["id"] == run)
            if r["executor_done"]:
                break
            if not r["active"]:
                raise Error("demo executor stopped: " + str(r["reason"]))
            time.sleep(.05)
        else:
            raise Error("demo executor did not finish")
        c = hub.record_candidate(run)
        result = hub.record_verify(run, "demo-unit")
        if not result.get("result", {}).get("passed"):
            raise Error("demo checks failed: " + str(result))
        # Deterministic demo review; real deployment supplies an independent model.
        hub.record_review(run, {"candidate_id": c["candidate_id"], "commit": c["commit"], "card_version": 1, "findings": []}, "demo-review")
        hub.checkpoint("T1", "collect", {"completed": "A1/A2/A3", "obstacles": "none", "next_step": "integrate"}, run)
        outcome = integrate(hub, "T1")
        print(json.dumps({"result": outcome, "demo_directory": str(root), "state_db": str(hub.ledger.path)}, ensure_ascii=False, indent=2))
    finally:
        if hub.status("T1")["tasks"][0]["state"] not in ("done", "cancelled"):
            hub.cancel("T1", "demo ended")


if __name__ == "__main__":
    main()
