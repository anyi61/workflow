"""JSON CLI. Profiles are chosen by ID; no command-string execution interface."""

import argparse
import json
from pathlib import Path
import sqlite3
import subprocess
import sys

from .db import Error, encode
from .integration import integrate, recover
from .lifecycle import DECISIONS, Hub


def load(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def parser():
    p = argparse.ArgumentParser(prog="python -m dispatcher")
    p.add_argument("--state-root", default=str(Path.home() / ".agent-hub"))
    p.add_argument("--project", required=True)
    sub = p.add_subparsers(dest="command", required=True)
    x = sub.add_parser("init-project")
    x.add_argument("--config", required=True)
    x = sub.add_parser("draft-card")
    x.add_argument("--task", required=True)
    x.add_argument("--input", required=True)
    x.add_argument("--worktree")
    x = sub.add_parser("freeze-card")
    x.add_argument("--task", required=True)
    x.add_argument("--base", required=True)
    x.add_argument("--approval-ref")
    x = sub.add_parser("checkpoint")
    x.add_argument("--task", required=True)
    x.add_argument("--phase", required=True, choices=("dispatch", "collect"))
    x.add_argument("--input", required=True)
    x.add_argument("--run")
    x = sub.add_parser("start-run")
    x.add_argument("--task", required=True)
    x.add_argument("--executor", required=True)
    x = sub.add_parser("record-candidate")
    x.add_argument("--run", required=True)
    for command in ("record-verify", "record-review"):
        x = sub.add_parser(command)
        x.add_argument("--run", required=True)
        x.add_argument("--key", required=True)
        if command == "record-review":
            x.add_argument("--input", required=True)
    x = sub.add_parser("decide")
    x.add_argument("--task", required=True)
    x.add_argument("--option", required=True, choices=DECISIONS)
    x.add_argument("--reason", required=True)
    x.add_argument("--actor", required=True)
    x.add_argument("--changes")
    x = sub.add_parser("cancel")
    x.add_argument("--task", required=True)
    x.add_argument("--reason", required=True)
    x = sub.add_parser("integrate")
    x.add_argument("--task", required=True)
    sub.add_parser("recover-integration")
    x = sub.add_parser("build-context")
    x.add_argument("--task", required=True)
    x.add_argument("--run")
    for command in ("status", "events", "show-card"):
        x = sub.add_parser(command)
        x.add_argument("--task", required=(command == "show-card"))
    return p


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    a = parser().parse_args(argv)
    try:
        hub = Hub(a.state_root, a.project, a.command == "init-project")
        if a.command == "init-project":
            result = hub.init_project(load(a.config))
        elif a.command == "draft-card":
            result = hub.draft_card(a.task, load(a.input), a.worktree)
        elif a.command == "freeze-card":
            result = hub.freeze_card(a.task, a.base, a.approval_ref)
        elif a.command == "checkpoint":
            result = hub.checkpoint(a.task, a.phase, load(a.input), a.run)
        elif a.command == "start-run":
            result = hub.start_run(a.task, a.executor)
        elif a.command == "record-candidate":
            result = hub.record_candidate(a.run)
        elif a.command == "record-verify":
            result = hub.record_verify(a.run, a.key)
        elif a.command == "record-review":
            result = hub.record_review(a.run, load(a.input), a.key)
        elif a.command == "decide":
            result = hub.decide(a.task, a.option, a.reason, a.actor, load(a.changes) if a.changes else None)
        elif a.command == "cancel":
            result = hub.cancel(a.task, a.reason)
        elif a.command == "integrate":
            result = integrate(hub, a.task)
        elif a.command == "recover-integration":
            result = recover(hub)
        elif a.command == "status":
            result = hub.status(a.task)
        elif a.command == "events":
            result = hub.events(a.task)
        elif a.command == "build-context":
            result = hub.build_context(a.task, a.run)
        else:
            result = hub.show_card(a.task)
        print(encode({"ok": True, "result": result}))
        return 0
    except (Error, OSError, ValueError, KeyError, TypeError, sqlite3.Error, subprocess.SubprocessError) as exc:
        print(encode({"ok": False, "error": str(exc)}), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
