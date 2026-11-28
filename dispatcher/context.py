"""Read-only, four-section executor context shared by the CLI and supervisor."""

import json
from pathlib import Path
import sqlite3

from .db import one, require


def previous_blockers(db, task, before_run):
    # Order by attempt, then evidence insertion. Never use task-wide counters or
    # future attempts when rebuilding context for a specific historical run.
    rows = db.execute(
        "SELECT e.*,r.version AS card_version FROM evidence e JOIN runs r ON r.id=e.run_id "
        "WHERE e.task_id=? AND e.late=0 AND (? IS NULL OR r.rowid<?) "
        "AND e.kind IN ('review','verify') ORDER BY r.rowid DESC,e.rowid DESC",
        (task, before_run, before_run))
    for row in rows:
        payload = json.loads(row["payload"])
        source = {"run_id": row["run_id"], "card_version": row["card_version"], "kind": row["kind"]}
        if row["kind"] == "review" and "blockers" in payload:
            # Only admitted blockers, preserving all original fields and wording.
            findings = [f for f in payload["blockers"] if f.get("blocks_acceptance") is True]
            # A later passing review resolves earlier blockers.
            return [dict(source, findings=findings)] if findings else []
        if row["kind"] == "verify" and payload.get("passed") is False:
            return [dict(source, result=payload)]
    return []


def build_context(hub, task, run=None):
    # SQLite enforces read-only access; no status(), deadline handling, event
    # recording, fingerprinting, or writes to either the ledger or worktree.
    db = sqlite3.connect(hub.ledger.path.as_uri() + "?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        t = one(db, "tasks", task)
        snapshot = db.execute("SELECT * FROM card_snapshots WHERE task_id=? AND version=?",
                              (task, t["version"])).fetchone()
        require(snapshot, "task has no frozen card")
        selected = one(db, "runs", run) if run else db.execute(
            "SELECT rowid AS attempt,* FROM runs WHERE task_id=? AND active=1", (task,)).fetchone()
        if selected:
            require(selected["task_id"] == task, "context run belongs to another task")
            require(selected["version"] == t["version"], "context run does not match current frozen card version")
            cutoff = db.execute("SELECT rowid FROM runs WHERE id=?", (selected["id"],)).fetchone()[0]
            run = selected["id"]
        else:
            cutoff = None  # Preview the next attempt when no run is active.
        card = json.loads(snapshot["content"])
        config = hub.config(db)
        rules = Path(__file__).resolve().parent.parent / "rules"
        instructions = {name: (rules / (name + ".md")).read_text(encoding="utf-8")
                        for name in ("base", "executor")}
        return {"task_id": task, "run_id": run, "card_version": t["version"], "sections": [
            {"name": "rules", "content": instructions},
            {"name": "task_card", "content": {"version": t["version"], "base_commit": snapshot["base_commit"],
                                               "sha256": snapshot["sha256"], "card": card}},
            {"name": "tips", "content": config.get("tips", {}).get(card["task_type"], [])},
            {"name": "previous_blockers", "content": previous_blockers(db, task, cutoff)}]}
    finally:
        db.close()
