"""Hermetic tests of what a running build tells about itself: the reader on the builder and the checks on this side."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts/agent"))
import build_change as bc  # noqa: E402
from progress import Cleaner, Progress, log_lines  # noqa: E402

READER = ROOT / "ansible/roles/builder/files/read-progress"
JOB = "20260102T030405Z-0a1b2c"
KEY = "sk-" + "a" * 30


def says(text, **usage):
    return {"type": "assistant", "message": {"id": f"m{len(text)}", "usage": usage, "content": [{"type": "text", "text": text}]}}


def uses(tool, number=1, **given):
    return {"type": "assistant", "message": {"id": f"u{number}", "usage": {}, "content": [{"type": "tool_use", "name": tool, "input": given}]}}


ANSWER = {"type": "user", "timestamp": "2026-01-02T03:04:05.000Z", "message": {"content": [{"type": "tool_result", "content": "secret file"}]}}


class Folder(unittest.TestCase):
    def setUp(self):
        self.job = Path(self.enterContext(tempfile.TemporaryDirectory())) / JOB
        (self.job / "out").mkdir(parents=True)
        self.log = self.job / "out/worker.log"

    def write(self, *events):
        self.log.write_text("\n".join(event if isinstance(event, str) else json.dumps(event) for event in events) + "\n")


class Reader(Folder):
    def read(self, action="progress"):
        done = subprocess.run([sys.executable, "-I", READER, action, self.job], capture_output=True, timeout=20, check=True)
        return json.loads(done.stdout) if action == "progress" else done.stdout

    def test_a_log_becomes_numbers(self):
        self.write(says("Let me look.", input_tokens=2, cache_read_input_tokens=100, cache_creation_input_tokens=10), ANSWER,
                   uses("Bash", command="cd /x && TOKEN=abc git commit -m 'private words'"), ANSWER,
                   uses("Edit", 2, file_path="/var/lib/builder/j/work/repo/src/a.ts"), "half a li")
        found = self.read()
        self.assertEqual(("build", 3, 1, "Let me look."), (found["phase"], found["turn"], found["commits"], found["note"]))
        self.assertEqual([("Bash", "git commit"), ("Edit", "src/a.ts")], [(one["tool"], one["what"]) for one in found["actions"]])
        self.assertEqual((2, 100, 10), tuple(found["tokens"][name] for name in ("input", "read", "write")))

    def test_the_setup_comes_before_the_log(self):
        self.assertEqual("setup", self.read()["phase"])

    def test_hostile_logs(self):
        for line in ("null", "[]", '{"type": "assistant"}', '{"type": "assistant", "message": []}', '{"type": "assistant", "message": {"content": 5, "usage": 5}}',
                     '{"type": "assistant", "message": {"id": [], "usage": {"input_tokens": "x"}, "content": [1, {"type": "tool_use", "name": {}, "input": []}]}}',
                     '{"type": "system", "subtype": "thinking_tokens", "estimated_tokens_delta": 1e99}', "[" * 100_000, '{"type": "result", "total_cost_usd": NaN}'):
            with self.subTest(line=line[:60]):
                self.write(line)
                self.read()

    def test_the_answer_stays_small(self):
        self.write(*(uses("Read", number, file_path="/x/" + "ü" * 5000) for number in range(500)), says("n" * 100_000))
        self.assertLess(len(json.dumps(self.read())), 3200)

    def test_links_and_pipes_are_not_followed(self):
        self.log.symlink_to("/etc/passwd")
        self.assertEqual(("setup", b""), (self.read()["phase"], self.read("tail")))
        self.log.unlink()
        os.mkfifo(self.log)
        self.assertEqual(("setup", b""), (self.read()["phase"], self.read("tail")))


class State(Folder):
    def setUp(self):
        super().setUp()
        self.lanes = []
        self.clean = Cleaner([*bc.SECRETS.values(), *bc.PRIVATE.values()])
        self.progress = Progress(self.job, self.clean, (2, 10, 0.1, 4), 300, card="t_1", repo="stacks",
                                 on_lane=lambda *lanes: self.lanes.append(lanes))

    @property
    def state(self):
        return json.loads((self.job / "progress.json").read_text())

    def test_every_agreed_field_is_there_from_the_start(self):
        self.assertEqual({"v", "job", "card", "repo", "phase", "lane", "turn", "max_turns", "elapsed_s", "cost_usd", "commits", "current_tool",
                          "recent_actions", "last_note", "updated_at"}, set(self.state))
        self.assertEqual(("queued", JOB, "t_1"), (self.state["phase"], self.state["job"], self.state["card"]))

    def test_words_of_the_builder_are_checked_one_by_one(self):
        self.progress.heard({"phase": "done", "lane": "gold", "turn": -4, "commits": "many", "tokens": {"input": float("inf"), "output": True}, "extra": 1,
                             "actions": [{"tool": "\x1b[31mBash\u202e", "what": f"x {KEY}", "at": "never"}, 7], "note": f"a\n\u200bb\x00 {KEY} 100.101.102.103"})
        state = self.state
        self.assertEqual(("queued", None, 0, 0, 0), (state["phase"], state["lane"], state["turn"], state["commits"], state["cost_usd"]))
        self.assertEqual([{"at": 0, "tool": "Bash", "what": "x [removed]"}], state["recent_actions"])
        self.assertEqual("a b [removed] [removed]", state["last_note"])
        self.assertNotIn("extra", state)
        for junk in (None, [], "x", {"actions": {}, "tokens": [], "note": 5, "spent": float("nan")}):
            self.progress.heard(junk)

    def test_costs_add_up_over_two_passes(self):
        self.progress.heard({"phase": "build", "tokens": {"input": 14, "output": 6656, "read": 217480, "write": 50003}})
        self.assertEqual(0.29, self.state["cost_usd"])
        self.progress.spent(1.5)
        self.progress.heard({"phase": "build", "spent": 0.5}, fixing=True)
        self.assertEqual((2.0, "fix"), (self.state["cost_usd"], self.state["phase"]))

    def test_a_change_of_lane_is_told_once(self):
        for lane in ("plan", "plan", "api", "api"):
            self.progress.heard({"lane": lane})
        self.assertEqual([("plan", "api")], self.lanes)

    def test_a_log_shows_what_is_done_and_not_what_it_reads(self):
        raw = "\n".join(['lf an event"}}', json.dumps(says("Looking. </script>\x1b[2J")), json.dumps(uses("Bash", command=f"curl -H {KEY}", description="")),
                         json.dumps(ANSWER), json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "is_error": True}]}})]).encode()
        self.assertEqual(["Looking. </script>", "> Bash curl -H [removed]", "  failed"], log_lines(raw, self.clean)[-3:])
        self.assertLess(len(json.dumps(log_lines((json.dumps(says("ü" * 600)) + "\n").encode() * 2000, self.clean))), 14_001)
        self.assertEqual(["npm ci", "added 5 packages"], log_lines(b"npm ci\nadded 5 packages\n", self.clean))


if __name__ == "__main__":
    unittest.main()
