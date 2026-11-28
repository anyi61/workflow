import json
import time

from dispatcher.db import Error
from dispatcher.gitops import ensure_worktree
from helpers import ROOT, RepoCase, card


def sections(context):
    return {s["name"]: s["content"] for s in context["sections"]}


def blocker(text="上一轮阻断原文\n必须保留空格、引号：\"退出\" "):
    return {"severity": "low", "blocks_acceptance": True, "scope": "acceptance", "file": "output.txt",
            "line": 1, "trigger": "读取输出", "evidence": text, "origin": "original"}


class ContextTests(RepoCase):
    def blocked_attempt(self, findings):
        run = self.begin()
        self.candidate(run)
        self.hub.record_verify(run, "verify")
        self.hub.record_review(run, self.review(run, findings), "review")
        return run

    def test_first_context_has_four_sections_rules_snapshot_and_matching_tips(self):
        self.config["tips"] = {"code": ["Use configured tests only"], "docs": ["unrelated tip"]}
        self.prepare()
        changed = card()
        changed["title"] = "unfrozen title must not leak"
        self.hub.draft_card("T1", changed)
        result = self.cli("build-context", "--task", "T1")
        self.assertEqual(result.returncode, 0, result.stderr)
        context = json.loads(result.stdout)["result"]
        self.assertEqual([s["name"] for s in context["sections"]], ["rules", "task_card", "tips", "previous_blockers"])
        parts = sections(context)
        self.assertEqual(parts["previous_blockers"], [])
        self.assertEqual(parts["tips"], self.config["tips"]["code"])
        self.assertEqual(parts["task_card"]["card"], card())
        for name in ("base", "executor"):
            self.assertEqual(parts["rules"][name], (ROOT / "rules" / (name + ".md")).read_text(encoding="utf-8"))
        self.assertLessEqual(len(parts["rules"]["executor"].splitlines()), 20)

    def test_worker_uses_same_context_builder_and_active_run_selection(self):
        self.prepare()
        run = self.begin()
        expected = self.hub.build_context("T1", run)
        self.assertEqual(self.hub.build_context("T1"), expected)
        actual = json.loads((self.hub.directory / "logs" / run / "context.json").read_text(encoding="utf-8"))
        self.assertEqual(actual, expected)
        self.assertEqual(sections(actual)["previous_blockers"], [])

    def test_repair_context_contains_only_last_admitted_blockers_verbatim(self):
        self.prepare()
        original = blocker()
        suggestion = {"severity": "low", "blocks_acceptance": False, "evidence": "不要注入的风格建议"}
        pending = {"severity": "high", "blocks_acceptance": True, "evidence": "证据不足的猜测"}
        old_run = self.blocked_attempt([original, suggestion, pending])
        # A late result with valid-looking blockers must not contaminate context.
        self.hub.record_review(old_run, {"findings": [blocker("晚到伪阻断")]}, "late")
        preview = self.hub.build_context("T1")
        self.assertEqual(sections(preview)["previous_blockers"], [
            {"run_id": old_run, "card_version": 1, "kind": "review", "findings": [original]}])
        self.dispatch_checkpoint()
        repair_run = self.begin(executor="noop")
        result = self.cli("build-context", "--task", "T1", "--run", repair_run)
        self.assertEqual(result.returncode, 0, result.stderr)
        built = json.loads(result.stdout)["result"]
        self.assertEqual(sections(built)["previous_blockers"], sections(preview)["previous_blockers"])
        worker = json.loads((self.hub.directory / "logs" / repair_run / "context.json").read_text(encoding="utf-8"))
        self.assertEqual(built, worker)
        # Rebuilding first implementation context cannot see a later failed round.
        self.assertEqual(sections(self.hub.build_context("T1", old_run))["previous_blockers"], [])

    def test_only_immediately_previous_blocking_round_is_included(self):
        self.prepare()
        first = self.blocked_attempt([blocker("第一轮，不应继续重复")])
        self.dispatch_checkpoint()
        second_finding = blocker("第二轮，最新阻断")
        second = self.blocked_attempt([second_finding])
        feedback = sections(self.hub.build_context("T1"))["previous_blockers"]
        self.assertEqual(feedback, [{"run_id": second, "card_version": 1, "kind": "review", "findings": [second_finding]}])
        self.assertNotEqual(first, second)

    def test_failed_program_check_is_preserved_as_repair_feedback(self):
        self.config["checks"]["unit"]["argv"][-1] = "raise SystemExit(1)"
        self.prepare()
        run = self.begin()
        self.candidate(run)
        result = self.hub.record_verify(run, "verify")["result"]
        feedback = sections(self.hub.build_context("T1"))["previous_blockers"]
        self.assertEqual(feedback, [{"run_id": run, "card_version": 1, "kind": "verify", "result": result}])

    def test_context_does_not_change_ledger_or_worktree_even_after_deadline(self):
        self.prepare()
        ensure_worktree(self.config, self.wt, self.base)
        with self.hub.ledger.tx() as db:
            db.execute("UPDATE tasks SET deadline=? WHERE id='T1'", (time.time() - 1,))
        before_files = {str(p.relative_to(self.wt)): p.read_bytes() for p in self.wt.rglob("*") if p.is_file()}
        with self.hub.ledger.read() as observer:
            before = list(observer.iterdump())
            version = observer.execute("PRAGMA data_version").fetchone()[0]
            result = self.cli("build-context", "--task", "T1")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(list(observer.iterdump()), before)
            self.assertEqual(observer.execute("PRAGMA data_version").fetchone()[0], version)
            self.assertEqual(observer.execute("SELECT state FROM tasks WHERE id='T1'").fetchone()[0], "waiting")
        self.assertEqual(before_files, {str(p.relative_to(self.wt)): p.read_bytes() for p in self.wt.rglob("*") if p.is_file()})
        self.assertFalse((self.hub.directory / "logs").exists())

    def test_run_from_other_task_and_old_card_version_are_rejected(self):
        self.prepare()
        self.prepare("T2")
        run = self.begin()
        with self.assertRaisesRegex(Error, "another task"):
            self.hub.build_context("T2", run)
        self.hub.cancel("T1", "prepare version update")
        with self.hub.ledger.tx() as db:
            db.execute("UPDATE tasks SET state='waiting' WHERE id='T1'")
        self.hub.freeze_card("T1", self.base)
        with self.assertRaisesRegex(Error, "frozen card version"):
            self.hub.build_context("T1", run)
