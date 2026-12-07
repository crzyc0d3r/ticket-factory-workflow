"""Acceptance checks copied into each synthetic builder worktree."""
import unittest
from workpiece import PAPERS, describe, search


class SearchChecks(unittest.TestCase):
    def test_title_case(self):
        self.assertEqual([p["id"] for p in search(PAPERS, "FLASHATTENTION")], ["flash", "flash2"])

    def test_author(self):
        self.assertEqual([p["id"] for p in search(PAPERS, "dao")], ["flash", "mamba", "flash2"])

    def test_blank_and_no_matches(self):
        self.assertEqual(search(PAPERS, "   "), PAPERS)
        self.assertEqual(search(PAPERS, "missing"), [])


class CountChecks(unittest.TestCase):
    def test_counts(self):
        self.assertEqual(describe(search(PAPERS, "dao")), "3 papers")
        self.assertEqual(describe(search(PAPERS, "mamba")), "1 paper")
        self.assertEqual(describe([]), "0 papers")


if __name__ == "__main__":
    unittest.main()
