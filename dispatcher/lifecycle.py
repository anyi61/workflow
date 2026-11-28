"""Task state machine and public operations over the shared ledger."""

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time

from . import cards, gitops
from .db import Error, Ledger, digest, encode, event, one, require, uid

DECISIONS = ("add-repair", "continue", "split", "revise", "abandon", "other")
STATE_NAMES = {"waiting": "待执行", "executing": "执行中", "checking": "检查中",
               "reviewing": "审查中", "ready": "待集成", "done": "已完成",
               "decision": "待裁决", "cancelled": "已取消"}


def identifier(value):
    require(isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}", value),
            "invalid identifier")
    return value


def nonempty(value, label):
    require(isinstance(value, str) and value.strip(), f"missing {label}")
    return value


class Hub:
    def __init__(self, state_root, project, initialize=False):
        self.project = identifier(project)
        self.directory = (Path(state_root).expanduser().resolve() / project)
        self.ledger = Ledger(self.directory, initialize)

    def config(self, db):
        return json.loads(one(db, "projects", self.project)["config"])

    def init_project(self, config):
        require(isinstance(config, dict), "project configuration must be an object")
        config = json.loads(encode(config))
        nonempty(config.get("goal"), "project goal")
        repo = Path(config["repo"]).expanduser().resolve()
        require(Path(gitops.git(repo, "rev-parse", "--show-toplevel")).resolve() == repo,
                "repo must name the repository root")
        config["repo"] = str(repo)
        require(not gitops.inside(self.directory, repo), "shared state must be outside repository")
        roots = config.get("allowed_roots")
        require(isinstance(roots, list) and roots, "allowed_roots must be explicitly configured")
        config["allowed_roots"] = [str(Path(x).expanduser().resolve()) for x in roots]
        for r in config["allowed_roots"]:
            require(not gitops.inside(Path(r), repo), "worktree root overlaps main repository")
        branch = config.get("integration_branch")
        nonempty(branch, "integration_branch")
        require(gitops.git(repo, "symbolic-ref", "--short", "HEAD") == branch,
                "main worktree must be on integration_branch")
        gitops.git(repo, "check-ref-format", "refs/heads/" + branch)
        require(isinstance(config.get("test_configs"), list) and config["test_configs"],
                "test_configs must be nonempty")
        require(isinstance(config.get("lock_files", []), list), "invalid lock_files")
        gitops.fingerprint(repo, config)
        for group in ("executors", "checks"):
            require(isinstance(config.get(group), dict) and config[group], f"missing fixed {group}")
            for name, profile in config[group].items():
                identifier(name)
                require(isinstance(profile, dict), "profile must be object")
                argv = profile.get("argv")
                require(isinstance(argv, list) and argv and all(isinstance(x, str) and x and "\x00" not in x for x in argv),
                        "profile argv must be a nonempty string array")
                require(Path(argv[0]).is_absolute() and Path(argv[0]).is_file(), "profile executable must be an absolute file")
                timeout = profile.get("timeout", 300)
                require(type(timeout) in (int, float) and 0 < timeout <= 86400, "invalid profile timeout")
                profile["timeout"] = timeout
        require(type(config.get("total_timeout")) in (int, float) and 0 < config["total_timeout"] <= 604800,
                "total_timeout must be explicitly set in seconds (max 7 days)")
        reqs = config.get("requirements")
        require(isinstance(reqs, list) and reqs, "approved requirements required")
        for req in reqs:
            identifier(req["id"])
            nonempty(req.get("text"), "requirement text")
            nonempty(req.get("approval_ref"), "requirement approval_ref")
        with self.ledger.tx() as db:
            require(db.execute("SELECT count(*) FROM projects").fetchone()[0] == 0, "project already initialized")
            db.execute("INSERT INTO projects VALUES(?,?,?)", (self.project, encode(config), time.time()))
            for req in reqs:
                db.execute("INSERT INTO requirements VALUES(?,?,?)", (req["id"], req["text"], req["approval_ref"]))
            for milestone in config.get("milestones", []):
                db.execute("INSERT INTO milestones VALUES(?,?)", (identifier(milestone["id"]), milestone["description"]))
            event(db, None, None, "project_initialized")
        return {"project": self.project, "state_db": str(self.ledger.path)}

    def draft_card(self, task, card, worktree=None):
        identifier(task)
        require(isinstance(card, dict), "draft must be an object")
        with self.ledger.tx() as db:
            config = self.config(db)
            row = db.execute("SELECT * FROM tasks WHERE id=?", (task,)).fetchone()
            if row is None:
                require(worktree, "new task needs worktree path")
                path = gitops.validate_worktree(config, self.directory, worktree)
                for other in db.execute("SELECT worktree FROM tasks"):
                    p = Path(other[0])
                    require(not gitops.inside(path, p) and not gitops.inside(p, path), "task worktrees overlap")
                db.execute("INSERT INTO tasks(id,worktree) VALUES(?,?)", (task, str(path)))
            else:
                require(row["state"] in ("waiting", "decision"), "cannot edit a running or accepted task")
                require(not worktree or str(Path(worktree).resolve()) == row["worktree"], "cannot change worktree")
            db.execute("INSERT INTO card_drafts VALUES(?,?) ON CONFLICT(task_id) DO UPDATE SET content=excluded.content",
                       (task, encode(card)))
            event(db, task, None, "draft_saved")
        return {"task_id": task, "draft": True}

    def freeze_card(self, task, base, approval_ref=None):
        with self.ledger.tx() as db:
            t = one(db, "tasks", task)
            require(t["state"] in ("waiting", "decision"), "task cannot be frozen in current state")
            require(not db.execute("SELECT 1 FROM runs WHERE task_id=? AND (active=1 OR cleanup=0)", (task,)).fetchone(),
                    "old run has not stopped")
            draft = db.execute("SELECT content FROM card_drafts WHERE task_id=?", (task,)).fetchone()
            require(draft, "missing draft")
            card = json.loads(draft[0])
            config = self.config(db)
            cards.validate(card, config, {r[0] for r in db.execute("SELECT id FROM requirements")})
            base = gitops.commit(config["repo"], base)
            if t["version"]:
                old = json.loads(self._snapshot(db, t)["content"])
                new_criteria = cards.criteria(card)
                changed = any(new_criteria.get(k) != v for k, v in cards.criteria(old).items())
                require(not changed or (isinstance(approval_ref, str) and approval_ref.strip()),
                        "removing/changing approved criterion requires human approval_ref")
            dependencies = set(card.get("dependencies", []))
            for dependency in dependencies:
                one(db, "tasks", dependency)
                require(dependency != task, "self dependency")
                seen, pending = set(), [dependency]
                while pending:
                    dep = pending.pop()
                    require(dep != task, "dependency cycle")
                    if dep not in seen:
                        seen.add(dep)
                        pending.extend(r[0] for r in db.execute("SELECT dependency FROM task_dependencies WHERE task_id=?", (dep,)))
            version = t["version"] + 1
            db.execute("INSERT INTO card_snapshots VALUES(?,?,?,?,?,?,?)",
                       (task, version, encode(card), digest(card), base, approval_ref, time.time()))
            db.execute("DELETE FROM task_dependencies WHERE task_id=?", (task,))
            for dependency in dependencies:
                db.execute("INSERT INTO task_dependencies VALUES(?,?)", (task, dependency))
            db.execute("UPDATE tasks SET version=?,candidate_id=NULL WHERE id=?", (version, task))
            event(db, task, None, "card_frozen", {"version": version, "base_commit": base})
        return {"task_id": task, "version": version, "base_commit": base, "sha256": digest(card)}

    def _snapshot(self, db, task):
        row = db.execute("SELECT * FROM card_snapshots WHERE task_id=? AND version=?", (task["id"], task["version"])).fetchone()
        require(row, "task has no frozen card")
        return row

    def checkpoint(self, task, phase, content, run=None):
        require(phase in ("dispatch", "collect"), "invalid checkpoint phase")
        required = ("why_now", "dependencies", "verification") if phase == "dispatch" else ("completed", "obstacles", "next_step")
        require(isinstance(content, dict), "checkpoint must be an object")
        for field in required:
            nonempty(content.get(field), field)
        with self.ledger.tx() as db:
            t = one(db, "tasks", task)
            self._snapshot(db, t)
            if phase == "collect":
                require(run, "collect checkpoint requires run_id")
                r = one(db, "runs", run)
                require(r["task_id"] == task and r["version"] == t["version"], "checkpoint run/version mismatch")
                require(t["candidate_id"], "collect checkpoint requires candidate")
                content = dict(content, candidate_id=t["candidate_id"])
            else:
                require(t["state"] == "waiting", "dispatch checkpoint requires waiting task")
                # Bind to the next attempt; an old dispatch checkpoint cannot be reused.
                content = dict(content, attempt=db.execute("SELECT count(*) FROM runs WHERE task_id=?", (task,)).fetchone()[0] + 1)
            db.execute("INSERT INTO checkpoints VALUES(?,?,?,?,?,?,?)",
                       (uid(), task, t["version"], run, phase, encode(content), time.time()))
        return {"checkpoint": phase, "task_id": task}

    def _revoke(self, db, run, reason):
        db.execute("UPDATE runs SET active=0,revoked=?,reason=? WHERE id=? AND active=1", (time.time(), reason, run))

    def _pause(self, db, task, run, reason):
        db.execute("UPDATE tasks SET state='decision' WHERE id=?", (task,))
        if run:
            self._revoke(db, run, reason)
        event(db, task, run, reason, failure=True)

    def _live(self, db, run):
        t = one(db, "tasks", run["task_id"])
        if not run["active"] or t["version"] != run["version"] or t["state"] in ("decision", "cancelled", "done"):
            return False
        if time.time() >= run["deadline"]:
            self._pause(db, t["id"], run["id"], "total_timeout")
            return False
        return True

    def _budget(self, db, t):
        if t["deadline"] and time.time() >= t["deadline"]:
            self._pause(db, t["id"], None, "total_timeout")
            return False
        if t["repairs"] > t["repair_limit"] or t["reviews"] >= t["review_limit"] or t["infra"] > t["infra_limit"]:
            self._pause(db, t["id"], None, "budget_exceeded")
            return False
        return True

    def start_run(self, task, executor):
        run_id, problem = uid(), None
        with self.ledger.tx() as db:
            t = one(db, "tasks", task)
            require(t["state"] == "waiting", "task is not waiting")
            snapshot = self._snapshot(db, t)
            config = self.config(db)
            require(executor in config["executors"], "unknown fixed executor profile")
            require(not db.execute("SELECT 1 FROM integrations WHERE phase='pending'").fetchone(), "integration recovery required")
            require(not db.execute("SELECT 1 FROM runs WHERE task_id=? AND (active=1 OR cleanup=0)", (task,)).fetchone(),
                    "task already has an active run or unconfirmed process cleanup")
            for dep in db.execute("SELECT dependency FROM task_dependencies WHERE task_id=?", (task,)):
                require(one(db, "tasks", dep[0])["state"] == "done", "dependency not completed")
            attempt = db.execute("SELECT count(*) FROM runs WHERE task_id=?", (task,)).fetchone()[0] + 1
            points = db.execute("SELECT content FROM checkpoints WHERE task_id=? AND version=? AND phase='dispatch'",
                                (task, t["version"])).fetchall()
            require(any(json.loads(p[0]).get("attempt") == attempt for p in points), "missing current dispatch checkpoint")
            if not self._budget(db, t):
                problem = "budget/deadline exceeded; human decision required"
            else:
                now = time.time()
                deadline = t["deadline"] or now + config["total_timeout"]
                db.execute("UPDATE tasks SET deadline=?,state='executing' WHERE id=?", (deadline, task))
                token = uid()
                db.execute("INSERT INTO runs(id,task_id,version,token,started,deadline) VALUES(?,?,?,?,?,?)",
                           (run_id, task, t["version"], token, now, deadline))
                try:
                    path = gitops.validate_worktree(config, self.directory, t["worktree"])
                    target = one(db, "candidates", t["candidate_id"])["commit_sha"] if t["candidate_id"] else snapshot["base_commit"]
                    gitops.ensure_worktree(config, path, target)
                    # Validate required test configuration at reset target before touching residuals.
                    for name in config["test_configs"]:
                        gitops.safe_relative(path, name)
                        require(gitops.git(path, "cat-file", "-e", target + ":" + name, check=False).returncode == 0,
                                "reset target lacks test configuration: " + name)
                    archive = gitops.archive_reset(path, self.directory, task, run_id, target)
                    gitops.validate_test_configs(path, config)
                    gitops.fingerprint(path, config)
                    event(db, task, run_id, "worktree_reset", archive)
                    event(db, task, run_id, "run_started", {"executor": executor})
                except (Error, OSError, subprocess.SubprocessError) as exc:
                    self._infra_failure(db, task, run_id, str(exc))
                    db.execute("UPDATE runs SET cleanup=1 WHERE id=?", (run_id,))
                    problem = str(exc)
        if problem:
            raise Error(problem)
        logs = self.directory / "logs" / run_id
        logs.mkdir(parents=True, exist_ok=True)
        # Bootstrap import path explicitly: works with isolated/embedded Python too.
        root = str(Path(__file__).resolve().parent.parent)
        argv = [sys.executable, "-c", "import sys;sys.path.insert(0,sys.argv.pop(1));from dispatcher.processes import worker_main;worker_main()",
                root, str(self.directory.parent), self.project, run_id, token, executor]
        try:
            with (logs / "supervisor.log").open("wb") as output:
                kwargs = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {"start_new_session": True}
                proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=output, stderr=output,
                                        cwd=root, **kwargs)
            threading.Thread(target=proc.wait, daemon=True).start()
            # Reap only once it has exited; do not make command lifetime own supervisor.
            for _ in range(200):
                with self.ledger.read() as db:
                    r = one(db, "runs", run_id)
                    if r["ready"] or not r["active"]:
                        break
                if proc.poll() is not None:
                    raise Error("supervisor exited before ready; see supervisor.log")
                time.sleep(.025)
            else:
                raise Error("supervisor did not become ready; cleanup must be confirmed")
        except (OSError, Error) as exc:
            with self.ledger.tx() as db:
                r = one(db, "runs", run_id)
                if r["active"]:
                    self._pause(db, task, run_id, "supervisor_start_failed")
                # If Popen failed there is definitely no child. Otherwise fail closed.
                if isinstance(exc, OSError):
                    db.execute("UPDATE runs SET cleanup=1 WHERE id=?", (run_id,))
            raise Error(str(exc)) from exc
        return {"task_id": task, "run_id": run_id, "deadline": deadline}

    def _infra_failure(self, db, task, run, details):
        t = one(db, "tasks", task)
        db.execute("UPDATE tasks SET infra=infra+1 WHERE id=?", (task,))
        self._revoke(db, run, "infrastructure_failure")
        event(db, task, run, "infrastructure_failure", {"details": details}, True)
        if t["infra"] + 1 > t["infra_limit"]:
            self._pause(db, task, run, "infra_budget_exceeded")
        else:
            db.execute("UPDATE tasks SET state='waiting' WHERE id=?", (task,))

    def _wait_cleanup(self, run, timeout=5):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            with self.ledger.read() as db:
                if one(db, "runs", run)["cleanup"]:
                    return True
            time.sleep(.025)
        return False

    def record_candidate(self, run):
        rejected = False
        with self.ledger.tx() as db:
            r = one(db, "runs", run)
            if not self._live(db, r):
                event(db, r["task_id"], run, "late_candidate", failure=False)
                rejected = True
            else:
                t = one(db, "tasks", r["task_id"])
                require(t["state"] == "executing" and r["executor_done"], "executor must finish before recording candidate")
                config = self.config(db)
                path = gitops.validate_worktree(config, self.directory, t["worktree"])
                gitops.clean(path)
                sha = gitops.commit(path, "HEAD")
                gitops.ancestor(path, self._snapshot(db, t)["base_commit"], sha)
                fp = gitops.fingerprint(path, config)
                candidate = uid()
                db.execute("INSERT INTO candidates VALUES(?,?,?,?,?,?)", (candidate, run, sha, encode(fp), digest(fp), time.time()))
                db.execute("UPDATE tasks SET candidate_id=?,state='checking' WHERE id=?", (candidate, t["id"]))
                event(db, t["id"], run, "candidate_recorded", {"candidate_id": candidate, "commit": sha})
        if rejected:
            self._wait_cleanup(run)
            return {"late": True, "accepted": False}
        return {"candidate_id": candidate, "commit": sha, "fingerprint": digest(fp)}

    def _bound(self, db, task, run=None):
        require(task["candidate_id"], "no candidate")
        candidate = one(db, "candidates", task["candidate_id"])
        if run:
            require(candidate["run_id"] == run, "candidate belongs to another run")
        config = self.config(db)
        path = gitops.validate_worktree(config, self.directory, task["worktree"])
        gitops.clean(path)
        require(gitops.commit(path, "HEAD") == candidate["commit_sha"], "candidate commit changed")
        require(digest(gitops.fingerprint(path, config)) == candidate["fingerprint_sha"], "environment fingerprint changed")
        return candidate

    def _evidence(self, db, task, run, candidate, kind, payload, late, key):
        prior = db.execute("SELECT * FROM evidence WHERE run_id=? AND kind=? AND idem=?", (run, kind, key)).fetchone()
        if prior:
            require(prior["sha256"] == digest(payload), "idempotency key reused for different payload")
            return False
        db.execute("INSERT INTO evidence VALUES(?,?,?,?,?,?,?,?,?,?)",
                   (uid(), task, run, candidate, kind, encode(payload), digest(payload), int(late), key, time.time()))
        return True

    def _repair_failure(self, db, task, run, category):
        t = one(db, "tasks", task)
        db.execute("UPDATE tasks SET repairs=repairs+1 WHERE id=?", (task,))
        self._revoke(db, run, category)
        event(db, task, run, category, failure=True)
        if t["repairs"] + 1 > t["repair_limit"]:
            self._pause(db, task, run, "repair_budget_exceeded")
        elif t["reviews"] >= t["review_limit"]:
            self._pause(db, task, run, "review_budget_exceeded")
        else:
            db.execute("UPDATE tasks SET state='waiting' WHERE id=?", (task,))

    def record_verify(self, run, key):
        nonempty(key, "idempotency key")
        with self.ledger.tx() as db:
            r = one(db, "runs", run)
            t = one(db, "tasks", r["task_id"])
            old = db.execute("SELECT * FROM evidence WHERE run_id=? AND kind='verify' AND idem=?", (run, key)).fetchone()
            if old:
                return {"duplicate": True, "result": json.loads(old["payload"]), "late": bool(old["late"])}
            if not self._live(db, r):
                old_candidate = db.execute("SELECT id FROM candidates WHERE run_id=? ORDER BY created DESC LIMIT 1", (run,)).fetchone()
                self._evidence(db, t["id"], run, old_candidate[0] if old_candidate else None,
                               "verify", {"request": "late verification request"}, True, key)
                return {"late": True, "accepted": False}
            require(t["state"] == "checking", "program checks require checking state")
            self._bound(db, t, run)
            require(not r["verify_requested"] or r["verify_key"] == key, "verification already running")
            db.execute("UPDATE runs SET verify_requested=1,verify_key=? WHERE id=?", (key, run))
        # Worker owns both checks and executor so cancellation always kills their tree.
        end = time.monotonic() + 30
        while time.monotonic() < end:
            with self.ledger.read() as db:
                evidence = db.execute("SELECT * FROM evidence WHERE run_id=? AND kind='verify' AND idem=?", (run, key)).fetchone()
                r = one(db, "runs", run)
            if evidence:
                if not r["active"]:
                    self._wait_cleanup(run)
                return {"result": json.loads(evidence["payload"]), "late": bool(evidence["late"])}
            if not r["active"]:
                self._wait_cleanup(run)
                return {"accepted": False, "reason": r["reason"]}
            time.sleep(.05)
        return {"pending": True, "run_id": run, "message": "checks continue under supervisor; query status or repeat same key"}

    def finish_verify(self, run, key, payload):
        with self.ledger.tx() as db:
            r = one(db, "runs", run)
            t = one(db, "tasks", r["task_id"])
            live = self._live(db, r)
            if not live:
                old_candidate = db.execute("SELECT id FROM candidates WHERE run_id=? ORDER BY created DESC LIMIT 1", (run,)).fetchone()
                self._evidence(db, t["id"], run, old_candidate[0] if old_candidate else None, "verify", payload, True, key)
                return
            require(t["state"] == "checking" and r["verify_requested"], "unexpected check completion")
            try:
                self._bound(db, t, run)
            except Error as exc:
                payload = dict(payload, passed=False, binding_error=str(exc))
            if not self._evidence(db, t["id"], run, t["candidate_id"], "verify", payload, False, key):
                return
            if payload["passed"]:
                db.execute("UPDATE tasks SET state='reviewing' WHERE id=?", (t["id"],))
                event(db, t["id"], run, "checks_passed")
            else:
                self._repair_failure(db, t["id"], run, "checks_failed")

    def record_review(self, run, review, key):
        nonempty(key, "idempotency key")
        require(isinstance(review, dict) and isinstance(review.get("findings"), list), "review needs findings array")
        # The exact submitted payload is retained; unsupported blockers are normalized separately.
        with self.ledger.tx() as db:
            r = one(db, "runs", run)
            t = one(db, "tasks", r["task_id"])
            old = db.execute("SELECT * FROM evidence WHERE run_id=? AND kind='review' AND idem=?", (run, key)).fetchone()
            if old:
                require(json.loads(old["payload"])["submitted"] == review, "idempotency key reused for different review")
                return {"duplicate": True, "late": bool(old["late"])}
            if not self._live(db, r):
                old_candidate = db.execute("SELECT id FROM candidates WHERE run_id=? ORDER BY created DESC LIMIT 1", (run,)).fetchone()
                self._evidence(db, t["id"], run, old_candidate[0] if old_candidate else None, "review", {"submitted": review}, True, key)
                result = {"late": True, "accepted": False}
            else:
                require(t["state"] == "reviewing", "AI review requires passing program checks")
                c = self._bound(db, t, run)
                require(review.get("candidate_id") == c["id"] and review.get("card_version") == t["version"]
                        and review.get("commit") == c["commit_sha"], "review version/candidate mismatch")
                if t["reviews"] >= t["review_limit"]:
                    self._pause(db, t["id"], run, "review_budget_exceeded")
                    result = {"accepted": False, "reason": "review_budget_exceeded"}
                else:
                    blockers, pending = [], []
                    for finding in review["findings"]:
                        require(isinstance(finding, dict), "finding must be an object")
                        require(finding.get("severity") in ("high", "medium", "low"), "invalid severity")
                        require(type(finding.get("blocks_acceptance")) is bool, "blocks_acceptance must be boolean")
                        if not finding["blocks_acceptance"]:
                            continue
                        sufficient = all(isinstance(finding.get(k), str) and finding[k].strip()
                                         for k in ("file", "trigger", "evidence")) and type(finding.get("line")) is int and finding["line"] > 0
                        if sufficient:
                            gitops.safe_relative(Path(t["worktree"]), finding["file"])
                        scope = finding.get("scope") in ("acceptance", "regression", "security", "data")
                        if t["reviews"] > 0:
                            sufficient = sufficient and finding.get("origin") in ("original", "introduced_by_fix", "previously_missed")
                        if sufficient and scope:
                            blockers.append(finding)
                        else:
                            pending.append(finding)
                    payload = {"submitted": review, "blockers": blockers, "pending_validation": pending}
                    self._evidence(db, t["id"], run, c["id"], "review", payload, False, key)
                    db.execute("UPDATE tasks SET reviews=reviews+1 WHERE id=?", (t["id"],))
                    if blockers:
                        self._repair_failure(db, t["id"], run, "review_blocked")
                    else:
                        db.execute("UPDATE tasks SET state='ready' WHERE id=?", (t["id"],))
                        event(db, t["id"], run, "review_passed", {"pending_validation": len(pending)})
                    result = {"accepted": not blockers, "blockers": len(blockers), "pending_validation": len(pending)}
        with self.ledger.read() as db:
            if not one(db, "runs", run)["active"]:
                self._wait_cleanup(run)
        return result

    def decide(self, task, option, reason, actor, changes=None):
        require(option in DECISIONS, "unknown decision option")
        nonempty(reason, "decision reason")
        nonempty(actor, "human actor")
        changes = changes or {}
        require(isinstance(changes, dict), "changes must be object")
        require(set(changes) <= {"extend_seconds", "extra_reviews", "extra_infra", "resume", "children"}, "unknown decision change")
        with self.ledger.tx() as db:
            t = one(db, "tasks", task)
            require(t["state"] == "decision", "task is not awaiting human decision")
            require(not db.execute("SELECT 1 FROM runs WHERE task_id=? AND cleanup=0", (task,)).fetchone(),
                    "old process cleanup is unconfirmed; cannot resume")
            if option == "add-repair":
                db.execute("UPDATE tasks SET repair_limit=repair_limit+1 WHERE id=?", (task,))
            for key, column in (("extra_reviews", "review_limit"), ("extra_infra", "infra_limit")):
                if key in changes:
                    require(type(changes[key]) is int and changes[key] > 0, "budget increment must be positive integer")
                    db.execute(f"UPDATE tasks SET {column}={column}+? WHERE id=?", (changes[key], task))
            if "extend_seconds" in changes:
                value = changes["extend_seconds"]
                require(type(value) in (int, float) and 0 < value <= 604800, "invalid deadline extension")
                db.execute("UPDATE tasks SET deadline=? WHERE id=?", (max(t["deadline"] or time.time(), time.time()) + value, task))
            state = "decision"
            if option in ("add-repair", "continue") or (option == "other" and changes.get("resume") is True):
                state = "waiting"
            elif option == "abandon":
                state = "cancelled"
            elif option == "split":
                children = changes.get("children")
                require(isinstance(children, list) and children, "split requires registered child task ids")
                for child in children:
                    require(child != task, "task cannot be its own child")
                    one(db, "tasks", child)
                state = "cancelled"
            elif option == "revise":
                latest = db.execute("SELECT approval_ref FROM card_snapshots WHERE task_id=? AND version=?", (task, t["version"])).fetchone()
                require(latest and latest[0], "freeze revised card with human approval_ref first")
                last_run = db.execute("SELECT max(version) FROM runs WHERE task_id=?", (task,)).fetchone()[0]
                require(last_run is None or t["version"] > last_run, "revise requires a new card version")
                state = "waiting"
            db.execute("INSERT INTO decisions VALUES(?,?,?,?,?,?,?)", (uid(), task, option, reason, actor, encode(changes), time.time()))
            db.execute("UPDATE tasks SET state=? WHERE id=?", (state, task))
            event(db, task, None, "human_decision", {"option": option, "actor": actor, "changes": changes}, state == "cancelled")
        return {"task_id": task, "state": state, "state_label": STATE_NAMES[state]}

    def cancel(self, task, reason):
        nonempty(reason, "cancellation reason")
        with self.ledger.tx() as db:
            t = one(db, "tasks", task)
            require(t["state"] not in ("done", "cancelled"), "task already terminal")
            require(not db.execute("SELECT 1 FROM integrations WHERE phase='pending'").fetchone(), "recover pending integration first")
            runs = [r[0] for r in db.execute("SELECT id FROM runs WHERE task_id=? AND active=1", (task,))]
            for run in runs:
                self._revoke(db, run, "cancelled")
            db.execute("UPDATE tasks SET state='cancelled' WHERE id=?", (task,))
            event(db, task, runs[0] if runs else None, "cancelled", {"reason": reason}, True)
        return {"task_id": task, "state": "cancelled", "cleanup_confirmed": all(self._wait_cleanup(r) for r in runs)}

    def status(self, task=None):
        # Enforce deadlines even after a restart or while no worker is running.
        with self.ledger.tx() as db:
            self.config(db)
            for t in db.execute("SELECT * FROM tasks WHERE deadline IS NOT NULL AND deadline<=? AND state NOT IN ('done','cancelled','decision')", (time.time(),)).fetchall():
                # A pending Git operation must be reconciled before any state change.
                if db.execute("SELECT 1 FROM integrations WHERE task_id=? AND phase='pending'", (t["id"],)).fetchone():
                    continue
                r = db.execute("SELECT id FROM runs WHERE task_id=? AND active=1", (t["id"],)).fetchone()
                self._pause(db, t["id"], r[0] if r else None, "total_timeout")
            rows = [one(db, "tasks", task)] if task else db.execute("SELECT * FROM tasks ORDER BY id").fetchall()
            tasks = [dict(t, state_label=STATE_NAMES[t["state"]]) for t in rows]
            runs = [dict(r) for r in db.execute("SELECT id,task_id,version,active,cleanup,ready,executor_done,pid,child_pid,started,deadline,revoked,reason FROM runs ORDER BY started")]
            counts = {r[0]: r[1] for r in db.execute("SELECT category,count(*) FROM events WHERE failure=1 GROUP BY category")}
            completed = db.execute("SELECT count(*) FROM tasks WHERE state='done'").fetchone()[0]
            hints = ([f"completed {completed} tasks: retrospective due"] if completed and completed % 5 == 0 else [])
            hints += [f"{category}: {count} failures; retrospective due" for category, count in counts.items() if count >= 2]
            return {"project": self.project, "goal": self.config(db)["goal"], "tasks": tasks, "runs": runs,
                    "requirements": [dict(r) for r in db.execute("SELECT * FROM requirements")],
                    "milestones": [dict(r) for r in db.execute("SELECT * FROM milestones")], "retrospective_hints": hints}

    def show_card(self, task):
        with self.ledger.read() as db:
            t = one(db, "tasks", task)
            s = self._snapshot(db, t)
            previous = db.execute("SELECT kind,payload FROM evidence WHERE task_id=? AND late=0 ORDER BY created DESC LIMIT 10", (task,)).fetchall()
            config = self.config(db)
            card = json.loads(s["content"])
            return {"task_id": task, "version": t["version"], "base_commit": s["base_commit"], "sha256": s["sha256"],
                    "card": card, "tips": config.get("tips", {}).get(card["task_type"], []),
                    "previous_evidence": [dict(x, payload=json.loads(x["payload"])) for x in previous]}

    def build_context(self, task, run=None):
        from .context import build_context
        return build_context(self, task, run)

    def events(self, task=None):
        with self.ledger.read() as db:
            rows = db.execute("SELECT * FROM events WHERE (? IS NULL OR task_id=?) ORDER BY created", (task, task)).fetchall()
            return [dict(r, payload=json.loads(r["payload"])) for r in rows]
