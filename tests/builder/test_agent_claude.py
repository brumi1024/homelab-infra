"""Hermetic tests of the agent script: which lane it uses, when it changes lanes, and what it hands over."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

ROLE = Path(__file__).resolve().parents[2] / "ansible/roles/builder/files"
FAKE_CLAUDE = r"""#!/usr/bin/env bash
# Answers with the next prepared stream and records how it was called.
set -eu
number=$(( $(cat "$FAKE/count" 2>/dev/null || echo 0) + 1 ))
echo "$number" >"$FAKE/count"
jq -n --arg stdin "$(cat)" --args '{args: $ARGS.positional, stdin: $stdin, url: env.ANTHROPIC_BASE_URL,
    token: env.CLAUDE_CODE_OAUTH_TOKEN, key: env.ANTHROPIC_API_KEY}' -- "$@" >"$FAKE/call-$number"
cat "$FAKE/answer-$number"
"""
ANSWER = {"status": "ok", "summary": "Done.", "title": "Greet"}


def result(**fields) -> dict:
    return {"type": "result", "subtype": "success", "is_error": False, "session_id": "s-1", "total_cost_usd": 1.0} | fields


def refusal(status: int, **fields) -> dict:
    return result(is_error=True, api_error_status=status, result="You've hit your limit\nresets 3pm", **fields)


class AgentTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        (self.root / "claude").write_text(FAKE_CLAUDE)
        (self.root / "claude").chmod(0o755)
        (self.root / "prompt").write_text("Say hello.")

    def run_agent(self, *streams, lanes="plan api"):
        for number, stream in enumerate(streams, 1):
            lines = stream if isinstance(stream, list) else [stream]
            (self.root / f"answer-{number}").write_text("".join(
                (line if isinstance(line, str) else json.dumps(line)) + "\n" for line in lines))
        env = {"PATH": f"{self.root}:{os.environ['PATH']}", "HOME": str(self.root), "FAKE": str(self.root), "BUILD_LANES": lanes,
               "BUILD_MODEL": "claude-opus-5-6", "BUILD_BUDGET_USD": "15", "BUILD_MAX_TURNS": "300"}
        done = subprocess.run([ROLE / "agents/claude", self.root / "prompt", ROLE / "instructions.md", ROLE / "result.schema.json",
                               self.root / "answer.json", self.root / "worker.log"], env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual("", done.stderr)
        self.calls = [json.loads((self.root / f"call-{number}").read_text())
                      for number in range(1, int((self.root / "count").read_text() if (self.root / "count").exists() else 0) + 1)]
        return done.returncode, json.loads((self.root / "answer.json").read_text())

    def option(self, call: int, name: str) -> str | None:
        args = self.calls[call]["args"]
        return args[args.index(name) + 1] if name in args else None

    def test_the_plan_pays_and_no_key_is_near(self):
        code, answer = self.run_agent(result(structured_output=ANSWER))
        self.assertEqual((0, ANSWER | {"cost_usd": 1.0}), (code, answer))
        self.assertEqual(1, len(self.calls))
        call = self.calls[0]
        self.assertEqual(("http://127.0.0.1:8400", "added-by-the-model-gateway", None, "Say hello."),
                         (call["url"], call["token"], call["key"], call["stdin"]))

    def test_a_refused_plan_goes_on_with_the_key(self):
        for status in (401, 402, 403, 429):
            with self.subTest(status=status):
                (self.root / "count").unlink(missing_ok=True)
                code, answer = self.run_agent(refusal(status, total_cost_usd=4.0),
                                              result(structured_output=ANSWER, total_cost_usd=6.5))
                self.assertEqual((0, "ok", 6.5), (code, answer["status"], answer["cost_usd"]))
                self.assertEqual("Done.\nThe plan lane refused to go on: You've hit your limit resets 3pm", answer["summary"])
                second = self.calls[1]
                self.assertEqual(("http://127.0.0.1:8401", None, "added-by-the-model-gateway"),
                                 (second["url"], second["token"], second["key"]))
                self.assertEqual(("s-1", "11"), (self.option(1, "--resume"), self.option(1, "--max-budget-usd")))
                self.assertIn("Go on where you stopped", second["stdin"])
                self.assertEqual(2, (self.root / "worker.log").read_text().count('"type": "result"'))

    def test_a_refusal_before_any_session_repeats_the_request(self):
        code, _ = self.run_agent(refusal(401, session_id=None), result(structured_output=ANSWER))
        self.assertEqual((0, None, "Say hello."), (code, self.option(1, "--resume"), self.calls[1]["stdin"]))

    def test_the_last_lane_refusing_ends_the_job(self):
        for lanes, calls in (("plan", 1), ("plan api", 2)):
            with self.subTest(lanes=lanes):
                (self.root / "count").unlink(missing_ok=True)
                code, answer = self.run_agent(refusal(429), refusal(429), lanes=lanes)
                self.assertEqual((1, "refused_by_model", calls), (code, answer["stop_reason"], len(self.calls)))

    def test_other_failures_stay_on_the_lane(self):
        unchecked = {"type": "system", "decision_reason_code": "auto_mode_no_check_in_session"}
        for stream, reason in ((result(subtype="error_max_budget_usd", is_error=True), "budget"),
                               (result(subtype="error_max_turns", is_error=True), "max_turns"),
                               (result(is_error=True, api_error_status=529, result="Overloaded"), "error"),
                               (result(), "invalid_output"), ("Segmentation fault", "no_output"),
                               ([unchecked, result(structured_output=ANSWER)], "no_safety_check")):
            with self.subTest(reason=reason):
                (self.root / "count").unlink(missing_ok=True)
                code, answer = self.run_agent(stream)
                self.assertEqual((1, reason, 1), (code, answer["stop_reason"], len(self.calls)))

    def test_a_build_that_is_cut_off_keeps_its_log(self):
        (self.root / "claude").write_text("#!/usr/bin/env bash\necho halfway\nkill -KILL $PPID\n")
        with self.assertRaises(FileNotFoundError):
            self.run_agent()
        self.assertEqual("halfway\n", (self.root / "worker.log").read_text())

    def test_no_lane_starts_nothing(self):
        code, answer = self.run_agent(lanes="")
        self.assertEqual((1, "setup", 0), (code, answer["stop_reason"], len(self.calls)))


if __name__ == "__main__":
    unittest.main()
