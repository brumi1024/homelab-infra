"""Hermetic tests of what fetches the briefing and pushes it: the real script with a fake gate and a fake push service."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "scripts/agent/box/briefing-push"


class Push(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_POST(self):
        text = self.rfile.read(int(self.headers["Content-Length"])).decode()
        self.server.pushed.append({"path": self.path, "text": text, "headers": {name.lower(): value for name, value in self.headers.items()}})
        self.send_response(self.server.status)
        self.send_header("Location", "/stolen")
        self.send_header("Content-Length", "0")
        self.end_headers()

    do_GET = do_POST


class BriefingPush(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Push)
        self.server.pushed, self.server.status = [], 200
        threading.Thread(target=self.server.serve_forever, args=(0.05,), daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.settings("BOARD_URL=https://board.example/board/\n")
        self.good = {"v": 1, "at": int(time.time()), "text": "Two cards wait.\nOne is red.", "cards": ["t_0001", "t_a1b2c3d0"]}

    def settings(self, more: str = "") -> None:
        (self.root / "ntfy.env").write_text(f"NTFY_URL=http://127.0.0.1:{self.server.server_port}/topic\nNTFY_TOKEN=test-token\n{more}")

    def run_once(self, content: object = None, command: str = "", again: bool = False) -> subprocess.CompletedProcess:
        if not again:
            (self.root / "state/day").unlink(missing_ok=True)
        self.server.pushed.clear()
        (self.root / "answer").write_text(content if isinstance(content, str) else json.dumps(content))
        env = {"PATH": os.environ["PATH"], "HOME": str(self.root), "BRIEFING_COMMAND": command or f"cat '{self.root}/answer'",
               "BRIEFING_PUSH_STATE": str(self.root / "state"), "AGENT_DISPATCH_NTFY_FILE": str(self.root / "ntfy.env")}
        return subprocess.run([sys.executable, SCRIPT], capture_output=True, text=True, env=env, timeout=60)

    def assert_silent(self, done: subprocess.CompletedProcess, code: int) -> None:
        self.assertEqual((code, "", []), (done.returncode, done.stdout, self.server.pushed))
        self.assertEqual(bool(code), bool(done.stderr))

    def test_one_push_a_day(self):
        done = self.run_once(self.good)
        self.assertEqual((0, "", ""), (done.returncode, done.stdout, done.stderr))
        [pushed] = self.server.pushed
        self.assertEqual("Two cards wait.\nOne is red.\n\nhttps://board.example/board/#/card/t_0001\nhttps://board.example/board/#/card/t_a1b2c3d0", pushed["text"])
        self.assertEqual(("/topic", "Bearer test-token", "Morning briefing", "https://board.example/board/"),
                         (pushed["path"], *(pushed["headers"][name] for name in ("authorization", "title", "click"))))
        self.assert_silent(self.run_once(self.good, again=True), 0)
        (self.root / "state/day").write_text("2000-01-01\n")
        self.run_once(self.good, again=True)
        self.assertEqual(1, len(self.server.pushed))

    def test_a_clock_that_goes_back_gives_no_second_push(self):
        (self.root / "state").mkdir()
        (self.root / "state/day").write_text("2999-01-01\n")
        done = self.run_once(self.good, again=True)
        self.assert_silent(done, 1)
        self.assertIn("later day", done.stderr)

    def test_two_at_once_push_once(self):
        (self.root / "answer").write_text(json.dumps(self.good))
        env = {"PATH": os.environ["PATH"], "HOME": str(self.root), "BRIEFING_COMMAND": f"sh -c 'sleep 1; cat {self.root}/answer'",
               "BRIEFING_PUSH_STATE": str(self.root / "state"), "AGENT_DISPATCH_NTFY_FILE": str(self.root / "ntfy.env")}
        runs = [subprocess.Popen([sys.executable, SCRIPT], env=env) for _ in range(3)]
        self.assertEqual([0, 0, 0], [run.wait(timeout=60) for run in runs])
        self.assertEqual(1, len(self.server.pushed))

    def test_nothing_to_say_is_silence(self):
        self.assert_silent(self.run_once({}), 0)
        # A later run of the day may still find something.
        self.assertFalse((self.root / "state/day").exists())

    def test_what_cannot_be_fetched_is_said_in_the_journal(self):
        for command in ("false", "/nowhere/ssh", "sh -c 'echo leak >&2; exit 255'"):
            done = self.run_once(self.good, command=command)
            self.assert_silent(done, 1)
            self.assertRegex(done.stderr, r"\Abriefing-push: it was not fetched: \w+\n\Z")

    def test_what_is_no_briefing_of_this_morning_is_refused(self):
        now = int(time.time())
        for content in ("", "{", "[]", "null", "[" * 9000, '{"v":1}', self.good | {"v": 2}, self.good | {"at": now - 7300}, self.good | {"at": now + 900}, self.good | {"at": "1"},
                        self.good | {"at": True}, json.dumps(self.good | {"at": 0}).replace(": 0", ": NaN"), self.good | {"text": None}, self.good | {"text": " \u200b "}, self.good | {"text": "https://evil.example"},
                        self.good | {"cards": None}, self.good | {"cards": ["../t_0001"]}, self.good | {"cards": ["t_0001\n"]}, self.good | {"cards": [5]},
                        self.good | {"cards": ["t_0001"] * 9}, json.dumps(self.good) + " " * 20000):
            with self.subTest(content=str(content)[:80]):
                self.assert_silent(self.run_once(content), 1)

    def test_no_address_of_the_text_gets_out(self):
        bad = ["https://evil.example/x", "HTTP://EVIL", "(evil.example)", "www.evil", "me@evil", "[a](//evil.example)", "[a](//evil/x)", "![](//evil/p.png)", r"\\evil", "192.0.2.7:80", "2001:db8::1", "tel.evil", "evil\u3002example",
               "ht\u200btps://evil.example", "javascript:/evil", "mailto:evil", "\u202eelpmaxe.live"]
        done = self.run_once(self.good | {"text": f"Before {' '.join(bad)} after 2.5 days.\n{bad[0]}\nThe end.\x1b[1m\x00", "cards": []})
        self.assertEqual(0, done.returncode, done.stderr)
        self.assertEqual("Before after 2.5 days.\n\nThe end.[1m", self.server.pushed[0]["text"])

    def test_a_long_text_keeps_the_links(self):
        self.assertEqual(0, self.run_once(self.good | {"text": "é漢 " * 900, "cards": [f"t_{number:032x}" for number in range(8)]}).returncode)
        text = self.server.pushed[0]["text"]
        self.assertLessEqual(len(text.encode()), 4000)
        self.assertEqual(8, len(re.findall(r"^https://board\.example/board/#/card/t_[0-9a-f]{32}$", text, re.MULTILINE)))
        self.assertLessEqual(len(text.split("\n\n")[0]), 1500)

    def test_without_an_address_of_the_board_there_is_no_link(self):
        self.settings()
        self.assertEqual(0, self.run_once(self.good).returncode)
        self.assertEqual(self.good["text"], self.server.pushed[0]["text"])
        self.assertNotIn("click", self.server.pushed[0]["headers"])

    def test_a_push_that_fails_is_not_repeated_and_the_token_stays(self):
        for status in (307, 302, 500):
            self.server.status = status
            done = self.run_once(self.good)
            self.assertEqual((1, ["/topic"]), (done.returncode, [push["path"] for push in self.server.pushed]))
            self.assertIn("the phone was not told", done.stderr)
            self.assertNotIn("test-token", done.stderr)
            self.assert_silent(self.run_once(self.good, again=True), 0)
        (self.root / "ntfy.env").write_text("NTFY_URL=secret-place\nNTFY_TOKEN=test-token\n")
        self.assertNotIn("secret-place", self.run_once(self.good).stderr)


if __name__ == "__main__":
    unittest.main()
