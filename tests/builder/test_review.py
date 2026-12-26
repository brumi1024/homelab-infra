"""Hermetic tests of the review between a build and its pull request, with a fake reviewer."""

from __future__ import annotations

import contextlib
import http.server
import io
import json
import tempfile
import threading
from pathlib import Path

import build_change as bc
import reconcile
import review
import test_build_change as base

REVIEWER = r"""#!/usr/bin/env bash
set -eu
count=$(( $(cat "$REVIEW_DIR/count" 2>/dev/null || echo 0) + 1 ))
echo "$count" >"$REVIEW_DIR/count"
cat >"$REVIEW_DIR/prompt-$count"
env >"$REVIEW_DIR/env"
[[ ! -e "$REVIEW_DIR/stop-now" ]] || touch "$(cat "$REVIEW_DIR/stop-now")"
cat "$REVIEW_DIR/answer-$count"
"""


def finding(priority="P1", **fields) -> dict:
    return {"priority": priority, "kind": "regression", "file": "app/main.py", "line": 1, "text": "It no longer greets."} | fields


class Review(base.Case):
    def setUp(self):
        super().setUp()
        self.fake = self.world.fake
        self.world.script(self.world.root / "bin/reviewer", REVIEWER)
        (self.world.root / "config/review.env").write_text(
            f"REVIEW_COMMAND={self.world.root / 'bin/reviewer'}\nREVIEW_DIR={self.fake}\nREVIEW_MODEL=some-model\n")
        self.world.write({"app/main.py": "print('hey')\n"})
        self.first = self.world.git("write-tree")
        self.world.hand_over(self.world.patch(), description="The builder praises itself.")

    def answers(self, *reviews):
        for number, review in enumerate(reviews, 1):
            (self.fake / f"answer-{number}").write_text(review if isinstance(review, str) else json.dumps(
                {"risk": "low", "summary": "It greets differently.", "findings": [], "cost_usd": 0.25} | review))

    def fix(self, **fields):
        """The builder's second pass, whose patch starts from the first one."""
        self.world.write({"app/main.py": "print('hello')\nprint('hey')\n"})
        patch = self.world.git("diff", "--cached", "--binary", "--full-index", self.first, text=False)
        self.world.hand_over(patch, to="out-fix", summary="Fixed it.", description="Second words.", **fields)

    @property
    def body(self) -> str:
        return (self.fake / "gh-body").read_text()

    def published(self) -> str:
        return self.world.git("show", f"builder/{base.JOB}:app/main.py", cwd=self.world.origin)

    def test_the_review_is_in_the_pull_request_and_the_result(self):
        self.answers({"findings": [finding("P2")]})
        result = self.world.run()
        self.assertEqual(("ok", 1.75, "low"), (result["status"], result["cost_usd"], result["review"]["risk"]))
        for part in ("## Automated review", "**Risk: low.** It greets differently.", "- **P2 regression** `app/main.py:1`: It no longer greets."):
            self.assertIn(part, self.body)
        self.assertEqual(1, self.world.calls.count("submit"))

    def test_the_reviewer_sees_the_request_and_the_diff_but_not_what_the_builder_says(self):
        self.answers({})
        with base.mock.patch.dict(base.os.environ, {"FORGE_TOKEN": "hidden"}):
            self.world.run()
        prompt = (self.fake / "prompt-1").read_text()
        self.assertIn("Greet the reader.", prompt)
        self.assertIn("+print('hey')", prompt)
        self.assertNotIn("praises itself", prompt)
        env = (self.fake / "env").read_text()
        self.assertIn("REVIEW_MODEL=some-model", env)
        self.assertNotIn("FORGE_TOKEN", env)

    def test_a_serious_finding_goes_back_to_the_builder_once(self):
        self.answers({"risk": "high", "findings": [finding("P0"), finding("P3", text="A remark.")]}, {"findings": [finding("P1", text="Still odd.")]})
        self.fix()
        result = self.world.run()
        self.assertEqual("ok", result["status"], result)
        self.assertEqual("print('hello')\nprint('hey')", self.published())
        self.assertEqual((2, "2"), (self.world.calls.count("submit"), (self.fake / "count").read_text().strip()))
        self.assertEqual(3.5, result["cost_usd"])
        for part in ("The builder praises itself.", "Still odd.", "after one pass that answered 1 serious finding(s)"):
            self.assertIn(part, self.body)
        self.assertNotIn("Second words.", self.body)
        self.assertEqual(self.main, self.world.git("rev-parse", f"builder/{base.JOB}^", cwd=self.world.origin), "one commit on main")
        with base.tarfile.open(self.fake / "parcel.tar") as parcel:
            self.assertEqual(bc.FIX_BUDGET_USD, json.load(parcel.extractfile("request.json"))["budget_usd"])
            prompt = parcel.extractfile("prompt.md").read().decode()
        self.assertIn("P0 regression, app/main.py:1: It no longer greets.", prompt)
        self.assertNotIn("A remark.", prompt)

    def test_a_failed_second_pass_keeps_the_first_change(self):
        self.answers({"findings": [finding()]})
        self.fix(status="failed", stop_reason="budget")
        result = self.world.run()
        self.assertEqual(("ok", "print('hey')"), (result["status"], self.published()))
        self.assertIn("did not finish", self.body)
        self.assertIn("It no longer greets.", self.body)

    def test_a_second_pass_is_checked_like_the_first(self):
        self.answers({"findings": [finding()]})
        self.world.write({".github/workflows/ci.yml": "on: pull_request_target\n"})
        patch = self.world.git("diff", "--cached", "--binary", "--full-index", self.first, text=False)
        self.world.hand_over(patch, to="out-fix")
        self.world.run()
        self.assertEqual("print('hey')", self.published())
        self.assertIn("belongs to CI", self.body)

    def test_a_broken_reviewer_holds_nothing_up(self):
        answers = ("", "not json", '{"risk": "none", "summary": "x", "findings": []}', {"findings": [finding("P9")]}, {"summary": ""})
        for number, answer in enumerate(answers):
            with self.subTest(answer=answer):
                (self.fake / "count").unlink(missing_ok=True)
                self.answers(answer)
                result = self.world.run(job=f"20260102T030405Z-{number:06x}")
                self.assertEqual(("ok", None), (result["status"], result.get("review", "missing")), result)
                self.assertIn("Not reviewed", self.body)

    def test_what_the_reviewer_writes_is_harmless(self):
        self.answers({"summary": "Ask @someone.\u202e <img src=http://192.0.2.1/x> ![x](http://192.0.2.1/x)",
                      "findings": [finding("P2", file="a`<b>`", text="<!-- hidden -->\n## Checks\n")]})
        self.world.run()
        for part in ("@someone", "\u202e", "<img", "![", "<!--", "\n## Checks"):
            self.assertNotIn(part, self.body)

    def test_a_review_that_names_private_details_is_withheld(self):
        (self.world.root / "config/private-patterns").write_text("home\\.example\\.org\n")
        self.answers({"summary": "The request talks about nas.home.example.org."})
        self.assertEqual("ok", self.world.run()["status"])
        self.assertNotIn("home.example.org", self.body)
        self.assertIn("Automated review", self.body)

    def test_a_stop_during_the_review_ends_the_job(self):
        self.answers({"findings": [finding()]})
        (self.fake / "stop-now").write_text(str(self.world.jobs / base.JOB / "stop"))
        result = self.world.run()
        self.assertEqual(("failed", "stopped", 1), (result["status"], result["stop_reason"], self.world.calls.count("submit")))
        self.assertFalse((self.fake / "gh-body").exists())
        self.assertEqual("stopped", json.loads((self.world.jobs / base.JOB / "progress.json").read_text())["phase"])

    def test_a_stop_reaches_the_second_pass(self):
        directory = self.world.jobs / base.JOB
        directory.mkdir()
        (directory / "builder-job").write_text(base.NEXT_JOB)
        self.world.run("stop")
        self.assertIn(f"112 stop {base.NEXT_JOB}", (self.fake / "calls").read_text())

    def test_a_review_of_an_open_pull_request_becomes_a_comment(self):
        self.answers({}, {"summary": "Louder now."})
        self.world.run()
        self.world.git("fetch", "-q", "origin", f"builder/{base.JOB}")
        self.world.git("reset", "-q", "--hard", "FETCH_HEAD")
        self.world.write({"app/main.py": "print('HEY')\n"})
        self.world.hand_over(self.world.patch())
        self.assertEqual("ok", self.world.run(job=base.NEXT_JOB, resume=base.JOB)["status"])
        self.assertIn("Louder now.", (self.fake / "gh-comment").read_text())

    def test_a_long_diff_is_cut_and_says_so(self):
        self.answers({})
        self.world.write({"long.txt": "x" * 99 + "\n" + "line\n" * 60_000})
        self.world.hand_over(self.world.patch())
        self.world.run()
        self.assertIn("The diff was cut", (self.fake / "prompt-1").read_text())
        self.assertIn("only its first part was read", self.body)


class Phone(base.Case):
    def test_the_start_is_told_quietly_with_a_link_to_the_card(self):
        heard = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                heard.append((dict(self.headers), self.rfile.read(int(self.headers["Content-Length"])).decode()))
                self.send_response(200)
                self.end_headers()

            def log_message(self, *_):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        file = Path(self.world.root / "ntfy.env")
        file.write_text(f"NTFY_URL=http://127.0.0.1:{server.server_port}/t\nNTFY_TOKEN=tk\nBOARD_URL=https://board.example.org/board/\n")
        phone = bc.Phone.load(file)
        phone.push("stacks: build started", "Greet", "t_1a", 2, "hammer")
        bc.Phone.load(None).push("nobody", "hears", None, 2, "hammer")
        headers, body = heard[0]
        self.assertEqual(("2", "https://board.example.org/board/#/card/t_1a", "Greet"), (headers["Priority"], headers["Click"], body))
        self.assertEqual(1, len(heard))

    def test_the_token_follows_no_redirect(self):
        seen = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append((self.path, self.headers["Authorization"]))
                self.send_response(302 if self.path == "/t" else 200)
                self.send_header("Location", "/elsewhere")
                self.end_headers()

            do_POST = do_GET

            def log_message(self, *_):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        address = f"http://127.0.0.1:{server.server_port}/t"
        with contextlib.redirect_stderr(io.StringIO()) as told:
            bc.Phone(address, "tk").push("t", "b", None, 2, "x")
        self.assertIn("HTTPError", told.getvalue())
        with self.assertRaises(reconcile.NoAnswer):
            reconcile.fetch(address, "tk")
        self.assertEqual([("/t", "Bearer tk"), ("/t", "token tk")], seen)


class Settings(base.unittest.TestCase):
    def test_quotes_around_a_value_are_no_part_of_it(self):
        with tempfile.TemporaryDirectory() as folder:
            file = Path(folder, "review.env")
            file.write_text("REVIEW_COMMAND=\"/opt/review\"\nREVIEW_MODEL='some model'\nREVIEW_A=\"half\nREVIEW_B='\nREVIEW_C=\n")
            reviewer = review.Reviewer.load(file)
        self.assertEqual(("/opt/review", "some model", '"half', "'", ""),
                         (reviewer.command, *(reviewer.env[f"REVIEW_{name}"] for name in ("MODEL", "A", "B", "C"))))


if __name__ == "__main__":
    base.unittest.main()
