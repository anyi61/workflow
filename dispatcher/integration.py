"""Durable serial integration intent and Git fast-forward reconciliation."""

import json
from pathlib import Path
import time

from . import gitops
from .db import Error, event, one, require, uid


def integrate(hub, task):
    # Reservation persists across the Git mutation: SQLite cannot atomically commit
    # a Git ref. Recovery reconciles the recorded before/after values.
    with hub.ledger.tx() as db:
        t = one(db, "tasks", task)
        require(t["state"] == "ready", "task is not ready for integration")
        require(not db.execute("SELECT 1 FROM integrations WHERE phase='pending'").fetchone(), "integration lock held; recover first")
        c = hub._bound(db, t)
        r = one(db, "runs", c["run_id"])
        require(r["active"] and r["version"] == t["version"], "candidate run no longer valid")
        expired = not hub._live(db, r)
        if not expired:
            points = db.execute("SELECT content FROM checkpoints WHERE task_id=? AND version=? AND run_id=? AND phase='collect'",
                                (task, t["version"], c["run_id"])).fetchall()
            require(any(json.loads(p[0]).get("candidate_id") == c["id"] for p in points), "missing matching collect checkpoint")
            verify = db.execute("SELECT payload FROM evidence WHERE candidate_id=? AND kind='verify' AND late=0", (c["id"],)).fetchall()
            reviews = db.execute("SELECT payload FROM evidence WHERE candidate_id=? AND kind='review' AND late=0", (c["id"],)).fetchall()
            require(any(json.loads(x[0]).get("passed") for x in verify), "no passing checks for candidate")
            require(any("blockers" in json.loads(x[0]) and not json.loads(x[0])["blockers"] for x in reviews), "no passing review for candidate")
            config = hub.config(db)
            repo = Path(config["repo"])
            gitops.clean(repo)
            require(gitops.git(repo, "symbolic-ref", "--short", "HEAD") == config["integration_branch"], "integration branch changed")
            before = gitops.commit(repo, "HEAD")
            gitops.ancestor(repo, before, c["commit_sha"])
            operation = uid()
            db.execute("INSERT INTO integrations VALUES(?,?,?,?,?,?,?)",
                       (operation, task, c["id"], before, c["commit_sha"], "pending", time.time()))
            db.execute("UPDATE tasks SET integration_id=? WHERE id=?", (operation, task))
            # Stop supervisor timeout changes while durable integration is in flight.
            hub._revoke(db, c["run_id"], "integration_reserved")
            event(db, task, c["run_id"], "integration_reserved", {"integration_id": operation})
    if expired:
        hub._wait_cleanup(c["run_id"])
        raise Error("task deadline exceeded; human decision required")
    require(hub._wait_cleanup(c["run_id"]), "process cleanup unconfirmed; recover integration after cleanup")
    try:
        with hub.ledger.tx() as db:
            t = one(db, "tasks", task)
            hub._bound(db, t)
            gitops.clean(repo)
            require(gitops.commit(repo, "HEAD") == before, "integration target moved")
            require(gitops.git(repo, "symbolic-ref", "--short", "HEAD") == config["integration_branch"], "integration branch changed")
            gitops.git(repo, "merge", "--ff-only", "--no-edit", c["commit_sha"])
            gitops.clean(repo)
            require(gitops.commit(repo, "HEAD") == c["commit_sha"], "integration result mismatch")
            # Validate merged environment too; same files and bytes as approved candidate.
            require(gitops.digest(gitops.fingerprint(repo, config)) == c["fingerprint_sha"], "merged environment mismatch")
            db.execute("UPDATE integrations SET phase='completed' WHERE id=?", (operation,))
            db.execute("UPDATE tasks SET state='done' WHERE id=?", (task,))
            event(db, task, c["run_id"], "integrated", {"commit": c["commit_sha"]})
    except BaseException:
        # Keep lock even for a failed Git command: inspect actual Git state in recover.
        with hub.ledger.tx() as db:
            event(db, task, c["run_id"], "integration_interrupted", {"integration_id": operation}, True)
        raise
    return {"task_id": task, "state": "done", "state_label": "已完成", "commit": c["commit_sha"],
            "retrospective_hints": hub.status()["retrospective_hints"]}


def recover(hub):
    with hub.ledger.tx() as db:
        op = db.execute("SELECT * FROM integrations WHERE phase='pending'").fetchone()
        require(op, "no pending integration")
        t = one(db, "tasks", op["task_id"])
        c = one(db, "candidates", op["candidate_id"])
        r = one(db, "runs", c["run_id"])
        require(r["cleanup"], "process cleanup unconfirmed; integration remains locked")
        config = hub.config(db)
        repo = Path(config["repo"])
        gitops.clean(repo)
        require(gitops.git(repo, "symbolic-ref", "--short", "HEAD") == config["integration_branch"], "integration branch changed")
        actual = gitops.commit(repo, "HEAD")
        require(actual in (op["target_before"], op["target_after"]), "target diverged; keep lock for manual inspection")
        if actual == op["target_after"]:
            hub._bound(db, t)
            require(gitops.digest(gitops.fingerprint(repo, config)) == c["fingerprint_sha"], "merged environment mismatch")
            phase, state = "completed", "done"
        else:
            # No Git change occurred. Require human decision before another run.
            phase, state = "aborted", "decision"
        db.execute("UPDATE integrations SET phase=? WHERE id=?", (phase, op["id"]))
        db.execute("UPDATE tasks SET state=? WHERE id=?", (state, t["id"]))
        event(db, t["id"], c["run_id"], "integration_recovered", {"phase": phase}, phase == "aborted")
    return {"task_id": t["id"], "state": state, "phase": phase}
