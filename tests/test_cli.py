import json
from helpers import RepoCase, card


class CliTests(RepoCase):
    def test_entire_workflow_through_cli(self):
        self.prepare()
        started = self.cli("start-run", "--task", "T1", "--executor", "build")
        self.assertEqual(started.returncode, 0, started.stderr)
        run = json.loads(started.stdout)["result"]["run_id"]
        self.wait(lambda: next(r for r in self.hub.status()["runs"] if r["id"] == run)["executor_done"])
        result = self.cli("record-candidate", "--run", run)
        self.assertEqual(result.returncode, 0, result.stderr)
        result = self.cli("record-verify", "--run", run, "--key", "verify")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(json.loads(result.stdout)["result"]["result"]["passed"])
        review = self.root / "review.json"
        review.write_text(json.dumps(self.review(run)), encoding="utf-8")
        result = self.cli("record-review", "--run", run, "--key", "review", "--input", str(review))
        self.assertEqual(result.returncode, 0, result.stderr)
        point = self.root / "collect.json"
        point.write_text(json.dumps({"completed": "all", "obstacles": "none", "next_step": "integrate"}), encoding="utf-8")
        result = self.cli("checkpoint", "--task", "T1", "--phase", "collect", "--run", run, "--input", str(point))
        self.assertEqual(result.returncode, 0, result.stderr)
        result = self.cli("integrate", "--task", "T1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["result"]["state"], "done")

    def test_cli_initialization_and_read_commands(self):
        config = self.root / "project.json"
        config.write_text(json.dumps(self.config), encoding="utf-8")
        result = self.cli("init-project", "--config", str(config))
        self.assertEqual(result.returncode, 0, result.stderr)
        from dispatcher.lifecycle import Hub
        self.hub = Hub(self.state, "demo")
        c = self.root / "card.json"
        c.write_text(json.dumps(card()), encoding="utf-8")
        result = self.cli("draft-card", "--task", "T1", "--worktree", str(self.wt), "--input", str(c))
        self.assertEqual(result.returncode, 0, result.stderr)
        result = self.cli("freeze-card", "--task", "T1", "--base", self.base)
        self.assertEqual(result.returncode, 0, result.stderr)
        for name in ("status", "show-card", "events"):
            with self.subTest(name=name):
                result = self.cli(name, "--task", "T1")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertTrue(json.loads(result.stdout)["ok"])

    def test_cli_bad_input_and_no_arbitrary_shell_argument(self):
        self.prepare()
        result = self.cli("start-run", "--task", "T1", "--executor", "build", "--command", "echo unsafe")
        self.assertEqual(result.returncode, 2)
        result = self.cli("freeze-card", "--task", "missing", "--base", self.base)
        self.assertEqual(result.returncode, 2)
        self.assertFalse(json.loads(result.stderr)["ok"])

    def test_five_completions_prompt_retrospective(self):
        self.prepare()
        # Threshold arithmetic is tested directly; real completion is tested separately.
        for i in range(2, 6):
            self.prepare("T" + str(i))
        with self.hub.ledger.tx() as db:
            db.execute("UPDATE tasks SET state='done'")
        self.assertTrue(any("completed 5" in h for h in self.hub.status()["retrospective_hints"]))
