"""Hermetic tests of what copies the skills of Hermes out of a mirror."""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "scripts/agent/box/hermes-skill-sync"


class SkillSync(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.snapshot = self.root / "snapshot-1"
        self.source, self.target = self.root / "mirror/skills", self.root / "home/external-skills"
        self.skill("brief-me", "See @BOARD_URL@/#/card/x and @BOARD_URL@.\n")
        self.skill("shape-card", "Shape.\n")
        (self.root / "mirror").symlink_to(self.snapshot)

    def skill(self, name: str, text: str) -> Path:
        folder = self.snapshot / "skills" / name
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "SKILL.md").write_text(text)
        return folder

    def sync(self) -> subprocess.CompletedProcess:
        return subprocess.run([SCRIPT, self.source, self.target], capture_output=True, text=True, timeout=30,
                              env={"PATH": os.environ["PATH"], "BOARD_PUBLIC_URL": "https://board.example/board"})

    def there(self) -> dict[str, str]:
        return {str(path.relative_to(self.target)): path.read_text() for path in self.target.rglob("*") if path.is_file()}

    def test_the_skills_follow_the_mirror(self):
        (self.snapshot / "skills/README.md").write_text("no skill")
        (self.snapshot / "skills/empty").mkdir()
        done = self.sync()
        self.assertEqual((0, "", ""), (done.returncode, done.stdout, done.stderr))
        wanted = {"brief-me/SKILL.md": "See https://board.example/board/#/card/x and https://board.example/board.\n", "shape-card/SKILL.md": "Shape.\n"}
        self.assertEqual(wanted, self.there())
        self.assertFalse(any(path.is_symlink() for path in self.target.rglob("*")))
        (self.snapshot / "skills/brief-me/SKILL.md").unlink()
        self.skill("shape-card", "Shape better.\n")
        self.assertEqual(0, self.sync().returncode)
        self.assertEqual({"shape-card/SKILL.md": "Shape better.\n"}, self.there())
        self.assertEqual(["shape-card"], [path.name for path in self.target.iterdir()])

    def test_a_missing_source_takes_nothing_away(self):
        self.sync()
        before = self.there()
        (self.root / "mirror").unlink()
        self.assertEqual((1, before), (self.sync().returncode, self.there()))
        (self.root / "empty/skills").mkdir(parents=True)
        (self.root / "mirror").symlink_to(self.root / "empty")
        self.assertEqual((1, before), (self.sync().returncode, self.there()))

    def test_what_is_no_plain_skill_is_left_out(self):
        self.sync()
        (self.root / "secret").write_text("secret")
        for name in ("Upper", "two words", "dot.name", "new\nline"):
            self.skill(name, "bad")
        (self.snapshot / "skills/linked").mkdir()
        (self.snapshot / "skills/linked/SKILL.md").symlink_to(self.root / "secret")
        (self.snapshot / "skills/folder").symlink_to(self.snapshot / "skills/shape-card")
        (self.snapshot / "skills/deep/SKILL.md").mkdir(parents=True)
        # The version before stays, because the skill is still wanted.
        self.skill("shape-card", "x" * 65537)
        done = self.sync()
        self.assertEqual((1, 8), (done.returncode, done.stderr.count("left out")))
        self.assertEqual({"brief-me/SKILL.md", "shape-card/SKILL.md"}, set(self.there()))
        self.assertEqual("Shape.\n", self.there()["shape-card/SKILL.md"])

    def test_a_link_in_the_folder_of_hermes_is_no_way_out(self):
        self.sync()
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "keep").write_text("x")
        (self.target / "old").symlink_to(outside)
        self.assertEqual(0, self.sync().returncode)
        self.assertTrue((outside / "keep").is_file())


if __name__ == "__main__":
    unittest.main()
