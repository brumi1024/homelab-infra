"""Hermetic tests: a fake Hermes, a fake Messages API and a status file."""

from __future__ import annotations

import contextlib
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
SCRIPTS = HERE.parents[1] / "scripts/agent"
sys.path[:0] = [str(SCRIPTS), str(HERE)]
import ask_claude  # noqa: E402
import briefing  # noqa: E402
import fake_services as fake  # noqa: E402


class Briefing(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.world = fake.install(self.root, [])
        self.file = self.root / "state/briefing.json"
        self.web = fake.Web()
        self.addCleanup(self.web.close)
        self.web.answers["/messages"] = fake.says("Two cards wait.")
        for patch in (mock.patch.dict(os.environ, {"HOME": str(self.root), "FAKE_WORLD": str(self.world), "BRIEFING_HERMES": str(self.root / "hermes"),
                                                  "BRIEFING_STATE": str(self.root / "state"), "BOARD_STATUS_FILE": str(self.root / "status.json"),
                                                  "BRIEFING_REPORTS": str(self.root / "index.md"), "BRIEFING_CARDS_FILE": str(self.root / "cards.json")}),
                      mock.patch.object(ask_claude, "API", self.web.address("/messages"))):
            patch.start()
            self.addCleanup(patch.stop)
        self.status()

    def status(self, **fields) -> None:
        self.root.joinpath("status.json").write_text(json.dumps(
            {"v": 1, "at": time.time(), "login": {"days_left": 200}, "infra": [{"state": "clean", "diff": "secret-diff"}], "pulls": [], "spend": {"day": 77.7}} | fields))

    def cards(self, *cards: dict) -> None:
        self.world.write_text(json.dumps({**json.loads(self.world.read_text()), "cards": list(cards)}))

    def run_once(self, *words: str) -> int:
        self.said, self.errors = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(self.said), contextlib.redirect_stderr(self.errors):
            return briefing.main(list(words))

    def left(self) -> dict:
        self.assertEqual(0, self.run_once("--read"))
        return json.loads(self.said.getvalue())

    def asked(self) -> str:
        return self.web.asked("/messages")[-1]["content"]["messages"][0]["content"]

    def test_nothing_waits(self):
        self.root.joinpath("index.md").write_text("- 2026-01-01: failed - x\n")
        self.cards(fake.card("t_0001"), fake.card("t_0002", status="ready"))
        self.file.parent.mkdir()
        self.file.write_text("{}")
        self.assertEqual((0, False, {}), (self.run_once(), self.file.exists(), self.left()))
        self.assertEqual([], self.web.asked("/messages"))

    def issues(self, *cards: dict, at: float | None = None) -> None:
        empty = {"where": "ha-config", "number": 1, "title": "t", "by": "owner", "labels": [], "url": "", "created_at": "", "updated_at": "", "body": "secret-body", "comments": 0, "last": []}
        self.root.joinpath("cards.json").write_text(json.dumps({"v": 1, "at": at or time.time(), "left_out": 0, "cards": [empty | card for card in cards]}))

    def test_an_issue_that_waits_is_told_and_the_inbox_alone_is_no_reason(self):
        self.issues({"where": "inbox"}, {"title": "An idea"})
        self.assertEqual((0, {}), (self.run_once(), self.left()))
        self.issues({"where": "inbox"}, {"title": "Dim https://evil.example the hall\u202e", "labels": ["build", "state/blocked"]}, {"title": "Fan", "labels": ["state/review"]})
        self.run_once()
        self.assertEqual(["Issues that wait for an answer: 1 (Dim the hall).", "Issues that wait for a review: 1 (Fan).", "Open cards in the inbox: 1."], json.loads(self.asked()))
        self.assertEqual([], self.left()["cards"])

    def test_issues_that_are_old_or_damaged_are_told(self):
        self.issues(at=time.time() - 1200)
        self.run_once()
        self.assertEqual(["The list of issues is 20 minutes old."], json.loads(self.asked()))
        self.root.joinpath("cards.json").write_text("{")
        self.root.joinpath("state/calls.json").unlink()
        self.run_once()
        self.assertEqual(["No list of issues: the cards of the ops box cannot be read."], json.loads(self.asked()))

    def test_what_waits_goes_to_the_model_once_a_day(self):
        self.cards(fake.card("t_0001", title="Fan\u202e is loud", status="blocked"), fake.card("t_0002", title="Pin the proxy", status="review", body="secret-body"),
                   fake.card("t_0003", title="Again", started_at=5), fake.card("t_0004", title="Only an idea"))
        self.status(login={"days_left": 3}, infra=[{"state": "pending", "diff": "secret-diff"}, {"state": "failed", "tags": "x"}, {"state": "pending"}, {"state": "clean"}],
                    pulls=[{"card": "t_0002", "ci": "red", "state": "open", "url": "https://git.example/1", "ci_excerpt": "secret-log"},
                           {"card": "t_0009", "ci": "red", "state": "merged"}, {"card": "t_0001", "ci": "green", "state": "open"}])
        self.root.joinpath("index.md").write_text("- 2026-01-01: ok - x\n- 2026-01-02: attention - secret-report\n")
        (self.root / ".hermes/pending/skills").mkdir(parents=True)
        (self.root / ".hermes/pending/skills/0a1b2c3d.json").write_text("{}")
        self.assertEqual(0, self.run_once())
        self.assertEqual([
            "The Claude login of the ops box ends in 3 days.", "Merged changes that are not applied: 1 failed, 2 pending.",
            "Pull requests with red checks: 1 (Pin the proxy).", "Cards that wait for an answer: 2 (Fan is loud; Again).",
            "Cards that wait for a review: 1 (Pin the proxy).", "Proposed skills to approve in hermes chat: 1.",
            "The last nightly report, of 2026-01-02, says: attention."], json.loads(self.asked()))
        content = self.web.asked("/messages")[0]["content"]
        self.assertEqual("claude-sonnet-5-6", content["model"])
        self.assertNotIn("tools", content)
        self.assertNotRegex(json.dumps(content), r"secret|https?://|77\.7|test-key")
        self.assertEqual(("Two cards wait.", ["t_0002", "t_0001", "t_0003"]), ((left := self.left())["text"], left["cards"]))
        self.assertLess(abs(time.time() - left["at"]), 60)
        self.assertEqual(0o600, stat.S_IMODE(self.file.stat().st_mode))
        # Another run of the same day costs nothing.
        self.assertEqual(0, self.run_once())
        self.assertEqual(1, len(self.web.asked("/messages")))
        self.assertTrue(self.left()["text"].startswith("- The Claude login"))

    def test_the_verbs_of_the_board(self):
        self.run_once()
        self.assertEqual([["kanban", "list", "--status", status, "--json"] for status in ("blocked", "review", "triage")], json.loads(self.world.read_text())["calls"])

    def test_what_the_status_can_say(self):
        for fields, said in (({"at": time.time() - 7200}, "is 120 minutes old"), ({"login": {"days_left": None}}, "is unknown"), ({"login": {"days_left": 7}}, "in 7 days"),
                             ({"at": None}, "cannot be read"), ({"infra": 5}, "cannot be read"), ({"infra": [{"state": "by hand"}]}, "1 by hand"),
                             ({"pulls": [{"card": "t_0009", "ci": "red", "state": "open"}]}, "red checks: 1.")):
            with self.subTest(fields=fields):
                self.status(**fields)
                self.assertEqual(0, self.run_once())
                (self.root / "state/calls.json").unlink()
                self.assertIn(said, self.asked())
        (self.root / "status.json").unlink()
        self.run_once()
        self.assertIn("cannot be read", self.asked())

    def test_without_a_usable_answer_the_plain_list_goes_out(self):
        self.cards(fake.card("t_0001", title="See https://evil.example Repo: x", status="blocked"))
        for answer in ((500, {}), fake.says("x", "refusal"), fake.says("https://evil.example"), (302, {}), (200, b"")):
            with self.subTest(answer=answer):
                self.web.answers["/messages"] = answer
                self.assertEqual(0, self.run_once())
                self.assertNotIn("evil", self.asked())
                self.assertEqual("- Cards that wait for an answer: 1 (See repository: x).", self.left()["text"])
                # A failed call is counted like any other.
                self.assertEqual(1, json.loads((self.root / "state/calls.json").read_text())["calls"])
                (self.root / "state/calls.json").unlink()
        self.assertEqual([], self.web.asked("/stolen"))
        (self.root / "state/calls.json").write_text("{")
        before = len(self.web.asked("/messages"))
        self.assertEqual(0, self.run_once())
        self.assertEqual(before, len(self.web.asked("/messages")))
        self.assertTrue(self.left()["text"])

    def test_a_board_that_does_not_answer_is_something_to_say(self):
        self.world.write_text(json.dumps({"cards": [], "calls": [], "broken": ["list"]}))
        self.run_once()
        self.assertIn("The board does not answer.", self.asked())

    def test_the_text_and_the_cards_are_bounded(self):
        self.cards(*(fake.card(f"t_{number:04x}", title="long " * 90, status="blocked") for number in range(40)))
        self.web.answers["/messages"] = fake.says("word " * 2000)
        self.run_once()
        left = self.left()
        self.assertEqual((True, 8), (1400 < len(left["text"]) <= 1500, len(left["cards"])))
        self.assertLess(len(self.asked()), 1500)

    def test_only_a_sound_file_is_read_out(self):
        good = {"v": 1, "at": 5, "text": "a", "cards": ["t_0001"]}
        self.file.parent.mkdir()
        for content, wanted in ((good, good), (good | {"text": "a\x1b[1m\u202eb", "more": "x", "cards": ["../x", 5, "t_0001\n", "t_0002"]}, {"v": 1, "at": 5, "text": "a[1mb", "cards": ["t_0002"]}),
                                (good | {"v": 2}, {}), (good | {"at": "x"}, {}), (good | {"at": True}, {}), (good | {"text": ["x"]}, {}), (good | {"cards": "t_0001"}, {}), ([], {}), (5, {})):
            self.file.write_text(json.dumps(content))
            self.assertEqual(wanted, self.left(), content)
        for raw in (b"", b"{", b"\xff", b"[" * 9000, b" " * 20000 + json.dumps(good).encode()):
            self.file.write_bytes(raw)
            self.assertEqual({}, self.left())
        self.file.unlink()
        self.assertEqual({}, self.left())

    def test_other_words_are_refused(self):
        for words in (["--write"], ["--read", "x"], [""]):
            self.assertEqual(2, self.run_once(*words))
        done = subprocess.run([sys.executable, SCRIPTS / "briefing.py", "--read"], capture_output=True, text=True, cwd=self.root)
        self.assertEqual((0, "{}\n", ""), (done.returncode, done.stdout, done.stderr))


if __name__ == "__main__":
    unittest.main()
