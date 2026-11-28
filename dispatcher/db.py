"""SQLite ledger. All mutations use a reserved write transaction."""

import contextlib
import hashlib
import json
import sqlite3
import time
import uuid


class Error(Exception):
    """A rejected operation, suitable for display at the CLI."""


def require(condition, message):
    if not condition:
        raise Error(message)


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def digest(value):
    return hashlib.sha256(encode(value).encode("utf-8")).hexdigest()


def uid():
    return uuid.uuid4().hex


SCHEMA = """
CREATE TABLE IF NOT EXISTS projects (
 id TEXT PRIMARY KEY, config TEXT NOT NULL, created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS milestones (
 id TEXT PRIMARY KEY, description TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS requirements (
 id TEXT PRIMARY KEY, text TEXT NOT NULL, approval_ref TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS tasks (
 id TEXT PRIMARY KEY, state TEXT NOT NULL DEFAULT 'waiting'
 CHECK(state IN ('waiting','executing','checking','reviewing','ready','done','decision','cancelled')),
 version INTEGER NOT NULL DEFAULT 0 CHECK(version>=0),
 worktree TEXT NOT NULL UNIQUE, candidate_id TEXT,
 repairs INTEGER NOT NULL DEFAULT 0 CHECK(repairs>=0), reviews INTEGER NOT NULL DEFAULT 0 CHECK(reviews>=0),
 infra INTEGER NOT NULL DEFAULT 0 CHECK(infra>=0), repair_limit INTEGER NOT NULL DEFAULT 2 CHECK(repair_limit>=0),
 review_limit INTEGER NOT NULL DEFAULT 3 CHECK(review_limit>=0), infra_limit INTEGER NOT NULL DEFAULT 2 CHECK(infra_limit>=0),
 deadline REAL, integration_id TEXT);
CREATE TABLE IF NOT EXISTS card_drafts (
 task_id TEXT PRIMARY KEY REFERENCES tasks(id), content TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS card_snapshots (
 task_id TEXT NOT NULL REFERENCES tasks(id), version INTEGER NOT NULL,
 content TEXT NOT NULL, sha256 TEXT NOT NULL, base_commit TEXT NOT NULL,
 approval_ref TEXT, created REAL NOT NULL, PRIMARY KEY(task_id, version));
CREATE TABLE IF NOT EXISTS task_dependencies (
 task_id TEXT REFERENCES tasks(id), dependency TEXT REFERENCES tasks(id),
 CHECK(task_id != dependency), PRIMARY KEY(task_id, dependency));
CREATE TABLE IF NOT EXISTS checkpoints (
 id TEXT PRIMARY KEY, task_id TEXT REFERENCES tasks(id), version INTEGER NOT NULL,
 run_id TEXT, phase TEXT NOT NULL, content TEXT NOT NULL, created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS runs (
 id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks(id), version INTEGER NOT NULL,
 active INTEGER NOT NULL DEFAULT 1, cleanup INTEGER NOT NULL DEFAULT 0,
 ready INTEGER NOT NULL DEFAULT 0, executor_done INTEGER NOT NULL DEFAULT 0,
 verify_requested INTEGER NOT NULL DEFAULT 0, verify_key TEXT, token TEXT NOT NULL,
 pid INTEGER, child_pid INTEGER, started REAL NOT NULL, deadline REAL NOT NULL,
 revoked REAL, reason TEXT);
CREATE UNIQUE INDEX IF NOT EXISTS single_active_run ON runs(task_id) WHERE active=1;
CREATE TABLE IF NOT EXISTS candidates (
 id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES runs(id), commit_sha TEXT NOT NULL,
 fingerprint TEXT NOT NULL, fingerprint_sha TEXT NOT NULL, created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS evidence (
 id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks(id), run_id TEXT NOT NULL REFERENCES runs(id),
 candidate_id TEXT REFERENCES candidates(id), kind TEXT NOT NULL, payload TEXT NOT NULL,
 sha256 TEXT NOT NULL, late INTEGER NOT NULL, idem TEXT NOT NULL, created REAL NOT NULL,
 UNIQUE(run_id, kind, idem));
CREATE TABLE IF NOT EXISTS events (
 id TEXT PRIMARY KEY, task_id TEXT REFERENCES tasks(id), run_id TEXT REFERENCES runs(id),
 category TEXT NOT NULL, failure INTEGER NOT NULL, payload TEXT NOT NULL, created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS decisions (
 id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks(id), option TEXT NOT NULL,
 reason TEXT NOT NULL, actor TEXT NOT NULL, changes TEXT NOT NULL, created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS integrations (
 id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks(id), candidate_id TEXT NOT NULL REFERENCES candidates(id),
 target_before TEXT NOT NULL, target_after TEXT NOT NULL, phase TEXT NOT NULL, created REAL NOT NULL);
CREATE UNIQUE INDEX IF NOT EXISTS serial_integration ON integrations((1)) WHERE phase='pending';
"""


class Ledger:
    def __init__(self, directory, initialize=False):
        self.directory = directory
        if initialize:
            directory.mkdir(parents=True, exist_ok=True)
        require((directory / "state.db").exists() or initialize, "project is not initialized")
        self.path = directory / "state.db"
        if initialize:
            with contextlib.closing(self.connect()) as db:
                db.execute("PRAGMA journal_mode=WAL")
                db.executescript(SCHEMA)
                for table in ("card_snapshots", "candidates", "evidence", "events", "decisions", "checkpoints"):
                    for action in ("UPDATE", "DELETE"):
                        db.execute(f"CREATE TRIGGER IF NOT EXISTS immutable_{table}_{action} "
                                   f"BEFORE {action} ON {table} BEGIN "
                                   "SELECT RAISE(ABORT, 'immutable ledger record'); END")

    def connect(self):
        db = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA synchronous=FULL")
        return db

    @contextlib.contextmanager
    def tx(self):
        db = self.connect()
        try:
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    @contextlib.contextmanager
    def read(self):
        db = self.connect()
        try:
            yield db
        finally:
            db.close()


def event(db, task, run, category, payload=None, failure=False):
    db.execute("INSERT INTO events VALUES(?,?,?,?,?,?,?)",
               (uid(), task, run, category, int(failure), encode(payload or {}), time.time()))


def one(db, table, key):
    # Table names are internal constants, never CLI input.
    row = db.execute(f"SELECT * FROM {table} WHERE id=?", (key,)).fetchone()
    require(row is not None, f"unknown {table} id: {key}")
    return row
