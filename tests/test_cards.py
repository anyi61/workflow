import sqlite3

from dispatcher.db import Error
from helpers import RepoCase, card


class CardTests(RepoCase):
    def test_three_sections_and_verification_required(self):
        self.init()
        cases = []
        for section in ("main_path", "boundaries", "non_goals"):
            for value in (None, []):
                c = card()
                c["acceptance"][section] = value
                cases.append(c)
        for verification in ({}, {"method": "guess", "details": "x"}, {"method": "human"}):
            c = card()
            c["acceptance"]["main_path"][0]["verification"] = verification
            cases.append(c)
        for c in cases:
            with self.subTest(card=c):
                self.hub.draft_card("T1", c, str(self.wt))
                with self.assertRaises(Error):
                    self.hub.freeze_card("T1", self.base)

    def test_technical_wording_is_not_blacklisted(self):
        c = card()
        c["acceptance"]["main_path"][0]["text"] = "5 秒内优雅退出进程"
        c["acceptance"]["main_path"][0]["verification"]["details"] = "发送退出信号，观察进程在 5 秒内退出且退出码为 0"
        self.prepare(data=c)
        self.assertEqual(self.hub.show_card("T1")["card"], c)

    def test_human_and_ai_review_require_nonempty_check_actions(self):
        self.init()
        for method in ("human", "ai_review"):
            for details in (None, "", " \n\t"):
                with self.subTest(method=method, details=details):
                    c = card()
                    v = {"method": method}
                    if details is not None:
                        v["details"] = details
                    c["acceptance"]["boundaries"][0]["verification"] = v
                    self.hub.draft_card("T1", c, str(self.wt))
                    with self.assertRaisesRegex(Error, "verification details"):
                        self.hub.freeze_card("T1", self.base)

    def test_subjective_human_action_can_be_frozen(self):
        c = card()
        c["acceptance"]["main_path"][0].update(text="美观、合理、高性能、优雅均需结合以下检查动作评价", verification={
            "method": "human", "details": "打开设置页，切换亮暗主题，核对标题未遮挡且按钮文字可读"})
        self.prepare(data=c)

    def test_program_check_and_requirement_ids_must_be_registered(self):
        self.init()
        for key in ("check", "requirement"):
            c = card()
            row = c["acceptance"]["main_path"][0]
            if key == "check":
                row["verification"]["check_id"] = "not-registered"
            else:
                row["requirement_ids"] = ["not-registered"]
            self.hub.draft_card("T1", c, str(self.wt))
            with self.subTest(key=key), self.assertRaises(Error):
                self.hub.freeze_card("T1", self.base)

    def test_snapshot_is_immutable_and_revision_preserves_counters(self):
        self.prepare()
        with self.hub.ledger.tx() as db:
            db.execute("UPDATE tasks SET repairs=2,reviews=1,infra=1 WHERE id='T1'")
            for statement in ("UPDATE card_snapshots SET content='{}'", "DELETE FROM card_snapshots"):
                with self.assertRaises(sqlite3.IntegrityError):
                    db.execute(statement)
        c = card()
        c["acceptance"]["main_path"][0]["text"] = "output.txt contains revised"
        self.hub.draft_card("T1", c)
        with self.assertRaisesRegex(Error, "approval"):
            self.hub.freeze_card("T1", self.base)
        self.hub.freeze_card("T1", self.base, "human approved revision")
        self.assertEqual(self.task()["version"], 2)
        self.assertEqual([self.task()[x] for x in ("repairs", "reviews", "infra")], [2, 1, 1])

    def test_dependency_and_checkpoint_gate(self):
        self.prepare()
        c = card()
        c["dependencies"] = ["T1"]
        self.prepare("T2", c)
        with self.assertRaisesRegex(Error, "dependency"):
            self.hub.start_run("T2", "build")
        self.hub.draft_card("T3", card(), str(self.worktrees / "T3"))
        self.hub.freeze_card("T3", self.base)
        with self.assertRaisesRegex(Error, "checkpoint"):
            self.hub.start_run("T3", "build")

    def test_dependency_cycle_rejected(self):
        self.prepare()
        c = card()
        c["dependencies"] = ["T1"]
        self.prepare("T2", c)
        c = card()
        c["dependencies"] = ["T2"]
        self.hub.draft_card("T1", c)
        with self.assertRaisesRegex(Error, "cycle"):
            self.hub.freeze_card("T1", self.base)

    def test_untrusted_paths_and_identifiers_rejected(self):
        self.init()
        for bad in (self.root / "outside", self.repo / "nested", self.hub.directory / "nested"):
            with self.subTest(path=bad), self.assertRaises(Error):
                self.hub.draft_card("T1", card(), str(bad))
        with self.assertRaises(Error):
            self.hub.draft_card("../escape", card(), str(self.wt))

    def test_symlink_worktree_alias_rejected(self):
        self.init()
        self.worktrees.mkdir()
        target = self.worktrees / "actual"
        target.mkdir()
        link = self.worktrees / "alias"
        try:
            link.symlink_to(target, target_is_directory=True)
        except OSError:
            self.skipTest("OS account lacks symlink privilege")
        with self.assertRaisesRegex(Error, "symlink"):
            self.hub.draft_card("T1", card(), str(link))

    def test_missing_test_config_rejected_at_init(self):
        (self.repo / "test.json").unlink()
        with self.assertRaisesRegex(Error, "missing test configuration"):
            self.init()

    def test_shared_state_inside_repository_rejected(self):
        from dispatcher.lifecycle import Hub
        hub = Hub(self.repo / "state", "bad", initialize=True)
        with self.assertRaisesRegex(Error, "outside"):
            hub.init_project(self.config)
