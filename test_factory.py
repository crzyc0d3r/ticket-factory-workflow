"""Behavioral checks against disposable repositories; never uses a remote."""
import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch
import subprocess

from factory import Factory, HERE, commit_fixture, exclusive, git, make_demo, revision, tracked_digest


class FactoryTests(unittest.TestCase):
    def setUp(self):
        # Keep fixture directories for inspectable failure evidence; no cleanup deletes.
        self.sandbox = Path(tempfile.mkdtemp(prefix="factory-check-"))
        self.root = self.sandbox / "repository"
        self.root.mkdir()
        git(self.root, "init", "-b", "main")
        git(self.root, "config", "user.name", "Workflow Test Fixture")
        git(self.root, "config", "user.email", "fixture@example.invalid")
        shutil.copyfile(HERE / "workpiece.py", self.root / "workpiece.py")
        shutil.copyfile(HERE / "workpiece_checks.py", self.root / "workpiece_checks.py")
        (self.root / "value.txt").write_text("base\n")
        commit_fixture(self.root, "Seed test workpiece")
        self.config = json.loads((HERE / "factory_config.json").read_text())
        self.factory = Factory(self.root, self.sandbox / "ledger", self.config)
        self.criteria = list(self.config["criteria"])

    def candidate(self, ticket="T-001", branch="build/one", filename="value.txt", contents="candidate\n"):
        self.factory.record(ticket, "intake", title="Synthetic test", status="ready")
        self.factory.spec(ticket, self.criteria)
        worktree = self.factory.station(ticket, branch)
        (worktree / filename).parent.mkdir(parents=True, exist_ok=True)
        (worktree / filename).write_text(contents)
        commit_fixture(worktree, "Build synthetic candidate")
        inspection = self.factory.inspect(ticket, worktree, self.criteria)
        self.assertEqual(inspection["verdict"], "PASS")
        return worktree, inspection

    def test_real_demo_rejects_then_merges_and_escalates(self):
        evidence = make_demo()
        self.assertEqual(evidence["failed_first_inspection"], "FAIL")
        self.assertEqual(evidence["search_result"], "merged")
        self.assertEqual(evidence["protected_result"], "needs-human")
        self.assertEqual(evidence["real_git_worktrees"].count("worktree "), 3)

    def test_inspection_cannot_skip_criteria(self):
        worktree, _ = self.candidate()
        with self.assertRaisesRegex(ValueError, "every criterion"):
            self.factory.inspect("T-001", worktree, self.criteria[:1])

    def test_revision_change_invalidates_verdict(self):
        worktree, verdict = self.candidate()
        (worktree / "value.txt").write_text("another revision\n")
        commit_fixture(worktree, "Change after inspection")
        with self.assertRaisesRegex(ValueError, "exact candidate revision"):
            self.factory.merge("T-001", "build/one", verdict)

    def test_wrong_ticket_station_cannot_supply_evidence(self):
        worktree, _ = self.candidate()
        self.candidate("T-002", "build/two", contents="other\n")
        with self.assertRaisesRegex(ValueError, "latest recorded worktree"):
            self.factory.inspect("T-002", worktree, self.criteria)

    def test_latest_failure_supersedes_previous_pass(self):
        worktree, passed = self.candidate()
        original = list(self.config["check"])
        self.config["check"] = [sys.executable, "-c", "raise SystemExit(8)"]
        failed = self.factory.inspect("T-001", worktree, self.criteria)
        self.assertEqual(failed["verdict"], "FAIL")
        self.config["check"] = original
        with self.assertRaisesRegex(ValueError, "most recent inspection"):
            self.factory.merge("T-001", "build/one", passed)

    def test_updated_spec_requires_new_inspection(self):
        _, verdict = self.candidate()
        self.factory.spec("T-001", self.criteria)
        with self.assertRaisesRegex(ValueError, "new spec requires"):
            self.factory.merge("T-001", "build/one", verdict)

    def test_protected_tests_cannot_be_approved_by_passing_checks(self):
        text = (HERE / "workpiece_checks.py").read_text() + "\n# altered fixture\n"
        _, verdict = self.candidate(filename="workpiece_checks.py", contents=text)
        result = self.factory.merge("T-001", "build/one", verdict)
        self.assertEqual(result["status"], "needs-human")
        self.assertIn("Protected path: workpiece_checks.py", result["reasons"])

    def test_merge_conflict_aborts_without_advancing_main(self):
        _, first = self.candidate()
        _, second = self.candidate("T-002", "build/two", contents="different candidate\n")
        self.assertEqual(self.factory.merge("T-001", "build/one", first)["status"], "merged")
        before = revision(self.root)
        result = self.factory.merge("T-002", "build/two", second)
        self.assertEqual(result["stage"], "merge-conflict")
        self.assertEqual(revision(self.root), before)
        self.assertEqual(git(self.root, "status", "--porcelain")["stdout"], "")

    def test_combined_check_failure_aborts_merge(self):
        _, verdict = self.candidate()
        before = revision(self.root)
        self.config["check"] = [sys.executable, "-c", "raise SystemExit(7)"]
        result = self.factory.merge("T-001", "build/one", verdict)
        self.assertEqual(result["stage"], "integration-failed")
        self.assertEqual(result["check"]["code"], 7)
        self.assertEqual(revision(self.root), before)
        self.assertEqual(git(self.root, "status", "--porcelain")["stdout"], "")

    def test_merger_lock_excludes_other_mergers(self):
        _, verdict = self.candidate()
        with exclusive(self.factory.ledger / ".merge.lock"):
            with self.assertRaisesRegex(RuntimeError, "queue busy"):
                self.factory.merge("T-001", "build/one", verdict)

    def test_combined_check_mutation_is_preserved_and_aborted(self):
        _, verdict = self.candidate()
        before = revision(self.root)
        self.config["check"] = [sys.executable, "-c", "from pathlib import Path; Path('value.txt').write_text('mutated by check\\n')"]
        result = self.factory.merge("T-001", "build/one", verdict)
        self.assertEqual(result["stage"], "integration-failed")
        self.assertFalse(result["source_unchanged"])
        self.assertIn("mutated by check", Path(result["mutation_patch"]).read_text())
        self.assertEqual(revision(self.root), before)
        self.assertEqual((self.root / "value.txt").read_text(), "base\n")
        self.assertEqual(git(self.root, "status", "--porcelain")["stdout"], "")
        self.assertNotEqual(git(self.root, "rev-parse", "--verify", "MERGE_HEAD", allow_failure=True)["code"], 0)

    def test_branch_movement_cannot_replace_inspected_candidate(self):
        worktree, verdict = self.candidate()
        original_gate = self.factory.gate

        def move_branch(branch, candidate=None):
            result = original_gate(branch, candidate)
            (worktree / "value.txt").write_text("uninspected branch tip\n")
            commit_fixture(worktree, "Change branch concurrently")
            return result

        with patch.object(self.factory, "gate", side_effect=move_branch):
            result = self.factory.merge("T-001", "build/one", verdict)
        self.assertEqual(result["status"], "merged")
        self.assertEqual(result["candidate"], verdict["revision"])
        self.assertEqual((self.root / "value.txt").read_text(), "candidate\n")
        self.assertNotEqual(git(self.root, "merge-base", "--is-ancestor", "build/one", "HEAD", allow_failure=True)["code"], 0)

    def test_check_timeout_aborts_pending_merge(self):
        _, verdict = self.candidate()
        before = revision(self.root)
        from factory import command as actual_command

        def failing_command(args, cwd):
            if args[0] == sys.executable:
                raise subprocess.TimeoutExpired(args, 60)
            return actual_command(args, cwd)

        with patch("factory.command", side_effect=failing_command):
            with self.assertRaises(subprocess.TimeoutExpired):
                self.factory.merge("T-001", "build/one", verdict)
        self.assertEqual(revision(self.root), before)
        self.assertEqual(git(self.root, "status", "--porcelain")["stdout"], "")
        self.assertNotEqual(git(self.root, "rev-parse", "--verify", "MERGE_HEAD", allow_failure=True)["code"], 0)

    def test_check_mutation_is_detected(self):
        worktree, _ = self.candidate()
        before = tracked_digest(worktree)
        self.config["check"] = [sys.executable, "-c", "from pathlib import Path; Path('value.txt').write_text('mutated')"]
        verdict = self.factory.inspect("T-001", worktree, self.criteria)
        self.assertEqual(verdict["verdict"], "FAIL")
        self.assertFalse(verdict["source_unchanged"])
        self.assertNotEqual(tracked_digest(worktree), before)


if __name__ == "__main__":
    unittest.main()
