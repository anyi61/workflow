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
        c = card()
        c["acceptance"]["main_path"][0]["text"] = "高性能"
        cases.append(c)
        for c in cases:
            with self.subTest(card=c):
                self.hub.draft_card("T1", c, str(self.wt))
                with self.assertRaises(Error):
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
