"""End-to-end offline rehearsal test running real Git, protected hooks, SwiftPM, and builds."""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import unittest

from spmcast.rehearse import run_rehearsal

TEMPLATE_DIR = Path(__file__).resolve().parents[1] / "template"


class RehearsalE2ETests(unittest.TestCase):
    def test_full_offline_rehearsal_on_starter_template(self) -> None:
        if shutil.which("swift") is None:
            self.skipTest("swift toolchain not installed")
        if os.environ.get("SPMCAST_RUN_SWIFT_TESTS", "1") == "0":
            self.skipTest("SPMCAST_RUN_SWIFT_TESTS=0")
        evidence = run_rehearsal(TEMPLATE_DIR, quick=True)
        self.assertEqual(evidence["status"], "passed")
        self.assertEqual(len(evidence["steps"]), 7)
        self.assertTrue(all(step["status"] == "passed" for step in evidence["steps"]))


if __name__ == "__main__":
    unittest.main()
