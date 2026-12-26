"""Runs the tests of the board's page, which are in board_app.js, where Node is there."""

from __future__ import annotations

import shutil
import subprocess
import unittest
from pathlib import Path


class BoardApp(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "needs node")
    def test_the_page(self):
        done = subprocess.run(["node", str(Path(__file__).with_name("board_app.js"))], capture_output=True, text=True, timeout=60)
        self.assertEqual((0, ""), (done.returncode, done.stderr))
        self.assertIn("tests of app.js", done.stdout)


if __name__ == "__main__":
    unittest.main()
