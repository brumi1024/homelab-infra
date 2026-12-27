"""Hermetic tests of cards as issues: the real scripts with a Forgejo on this machine that keeps issues and comments."""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlsplit

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
SCRIPTS = ROOT / "scripts/agent"
sys.path[:0] = [str(SCRIPTS), str(HERE)]
import board_dispatch as bd  # noqa: E402
import card_dispatch as cd  # noqa: E402
import cards  # noqa: E402
import cards_read  # noqa: E402
import estate_status as es  # noqa: E402
import plain_text as pt  # noqa: E402
import web_read  # noqa: E402
from test_board_dispatch import FAKE  # noqa: E402
from test_card_dispatch import AGENT, BUILD, HIDDEN, OWNER, World  # noqa: E402

HOUSE, INBOX = "owner/ha-config", "owner/inbox"
NOW = 1_800_000_000
LINUX = Path("/proc/uptime").exists()
FIELDS = {"status", "summary", "artifacts", "approval", "followups", "job_id", "session_id", "repo", "mode", "cost_usd", "duration_ms", "stop_reason", "card"}
GOOD = {"key": "idea:hall", "where": "ha-config", "title": "Dim the hall", "body": "Goal: at night, to a tenth.\n\n- after ten"}
# How a text that is not plain stands in a comment.
BLOCK = re.compile(r"[^\n]+:\n\n(`{3,})\n(.*)\n\1", re.DOTALL)
FINDING = {"key": "maint:disk:2027-01-01", "title": "Maintenance check fails: disk", "body": "The check `disk` fails."}
# Gives the words to the real agent-dispatch, as sudo would.
SUDO = """#!/bin/sh
[ "$1 $2 $3 $4" = "-n -u agent /usr/local/bin/agent-dispatch" ] || exit 99
shift 4
HOME='{home}' AGENT_DISPATCH_CARDS_FILE='{config}' AGENT_DISPATCH_STATE='{home}/jobs' exec '{dispatch}' "$@"
"""

# Stands for ops-dispatch and for hermes: cards go to the real script, all else to the fake board, and one call of a run fails before or after its work.
FRONT = """#!/bin/sh
echo x >> '{root}/calls'
[ "$(wc -l < '{root}/calls')" -ne "$(cat '{root}/fail-before')" ] || exit 1
if [ "$1" = card ]; then {cards} "$@"; else '{root}/fake' "$@"; fi > '{root}/said'
code=$?
[ "$(wc -l < '{root}/calls')" -ne "$(cat '{root}/fail-after')" ] || exit 1
cat '{root}/said'
exit $code
"""


class Forgejo:
    """The issues of some repositories behind HTTP. `lose` drops the connection before or after the next change."""

    def __init__(self):
        self.issues: dict[str, list[dict]] = {HOUSE: [], INBOX: []}
        self.asked, self.tokens = [], set()
        self.admin, self.has_issues, self.lose, self.broken, self.clock, self.on_list = False, True, "", {}, 0, lambda: None
        world = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def handle_any(self):
                world.handle(self)

            do_GET = do_POST = do_PATCH = do_PUT = do_DELETE = handle_any

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def at(self) -> str:
        self.clock += 1
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(NOW + self.clock))

    def file(self, repo: str, title: str, body: str = "", by: str = AGENT, state: str = "open", pull: dict | None = None, labels: tuple[str, ...] = ()) -> int:
        at = self.at()
        self.issues[repo].append({"number": len(self.issues[repo]) + 1, "title": title, "body": body, "state": state, "user": {"login": by}, "pull_request": pull,
                                  "labels": [{"id": 1, "name": name} for name in labels], "created_at": at, "updated_at": at, "said": []})
        return len(self.issues[repo])

    def say(self, repo: str, number: int, text: str, by: str = OWNER):
        issue = self.issues[repo][number - 1]
        issue["said"].append({"body": text, "user": {"login": by}, "created_at": self.at()})
        issue["updated_at"] = issue["said"][-1]["created_at"]

    def said(self, repo: str, number: int) -> list[str]:
        return [comment["body"] for comment in self.issues[repo][number - 1]["said"]]

    def changes(self) -> list[tuple]:
        return [entry for entry in self.asked if entry[0] != "GET"]

    def handle(self, request: BaseHTTPRequestHandler):
        place, content = urlsplit(request.path), None
        if length := int(request.headers.get("Content-Length") or 0):
            content = json.loads(request.rfile.read(length))
        path = place.path.removeprefix("/api/v1/repos/")
        self.asked.append((request.command, path, content))
        self.tokens.add(request.headers.get("Authorization"))
        lose, self.lose = (self.lose, "") if request.command != "GET" else ("", self.lose)
        status, answer = (0, None) if lose == "before" else self.answer(request.command, path, content, parse_qs(place.query))
        if lose:
            request.close_connection = True
            return
        raw = json.dumps(answer).encode()
        request.send_response(status)
        request.send_header("Content-Length", str(len(raw)))
        request.end_headers()
        request.wfile.write(raw)

    def answer(self, method: str, path: str, content: dict | None, query: dict) -> tuple[int, object]:
        repo, rest = "/".join(path.split("/")[:2]), "/".join(path.split("/")[2:])
        if (method, rest) in self.broken or repo not in self.issues:
            return self.broken.get((method, rest), 404), {}
        issues = self.issues[repo]
        if (method, rest) == ("GET", ""):
            return (200, {"permissions": {"admin": self.admin, "push": True, "pull": True}, "has_issues": self.has_issues}) if not path.endswith("/") else (404, {})
        if not self.has_issues:
            return 404, {}
        if (method, rest) == ("POST", "issues"):
            number = self.file(repo, content["title"].strip(), content["body"])
            return 201, self.shown(issues[number - 1])
        if (method, rest) == ("GET", "issues"):
            self.on_list()
            state, page = query["state"][0], int(query["page"][0])
            found = [self.shown(issue) for issue in issues if state in ("all", issue["state"]) and issue["pull_request"] is None]
            return 200, found[(page - 1) * 50:page * 50]
        if match := re.fullmatch(r"issues/(\d+)(/comments)?", rest):
            if not 0 < int(match[1]) <= len(issues) or issues[int(match[1]) - 1].get("deleted"):
                return 404, {}
            if match[2] and method == "POST":
                self.say(repo, int(match[1]), content["body"], AGENT)
                return 201, {}
            if method == "GET":
                issue = issues[int(match[1]) - 1]
                return 200, issue["said"] if match[2] else self.shown(issue)
        return 405, {}

    @staticmethod
    def shown(issue: dict) -> dict:
        return {name: value for name, value in issue.items() if name != "said"} | {"comments": len(issue["said"])}


class Case(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.home, self.forgejo, self.now = self.root / "home", Forgejo(), NOW
        self.addCleanup(self.forgejo.close)
        self.config = self.home / ".config/cards.env"
        (self.home / ".config/agent-dispatch").mkdir(parents=True)
        (self.home / ".config/agent-dispatch/builder.env").write_text("BUILDER_HOST=pve\nBUILDER_VMID=120\n")
        (self.home / ".config/agent-dispatch/private-patterns").write_text("our street\n")
        self.sink = self.root / "sink"
        self.sink.write_text(f"#!/bin/sh\ncat > '{self.root}/sent.json'\n")
        self.sink.chmod(0o755)
        self.settings()
        for patch in (mock.patch.dict(os.environ, {"HOME": str(self.home)}), mock.patch("cards.time.time", lambda: self.now)):
            patch.start()
            self.addCleanup(patch.stop)

    def settings(self, **more: str):
        self.config.write_text("".join(f"{name}={value}\n" for name, value in {
            "CARDS_FORGEJO_URL": self.forgejo.url, "CARDS_TOKEN": "test-token", "CARDS_HA_CONFIG": HOUSE, "CARDS_INBOX": INBOX,
            "CARDS_SEND": str(self.sink), **more}.items()))

    def run_it(self, *words: str, sent: object = b"") -> tuple[int, dict]:
        raw = sent if isinstance(sent, bytes) else sent.encode() if isinstance(sent, str) else json.dumps(sent).encode()
        said, self.errors = io.StringIO(), io.StringIO()
        with mock.patch.object(sys, "argv", ["cards.py", *words]), mock.patch.object(sys, "stdin", io.TextIOWrapper(io.BytesIO(raw))), \
                contextlib.redirect_stdout(said), contextlib.redirect_stderr(self.errors):
            code = cards.main()
        self.assertNotIn("test-token", said.getvalue() + self.errors.getvalue())
        return code, json.loads(said.getvalue() or "{}")

    def new(self, **fields) -> tuple[int, dict]:
        return self.run_it("new", sent=GOOD | fields)

    def assert_harmless(self, said: str) -> None:
        """A comment is plain, but for the mark that keeps a name from notifying, or each text in it that is not stands in a code block."""
        rest = re.sub(BLOCK, "", said)
        self.assertIsNone(pt.refusal("", rest.replace("@\u200b", "@")), said)
        for fence, text in BLOCK.findall(said):
            self.assertNotIn(fence, text)
            self.assertEqual(web_read.clean(text), text)

    def assert_refused(self, answer: tuple[int, dict], reason: str = "usage", code: int = 2):
        self.assertEqual((code, "blocked", reason, None), (answer[0], answer[1]["status"], answer[1]["stop_reason"], answer[1]["card"]))


class New(Case):
    def test_a_card_becomes_an_issue(self):
        code, answer = self.new()
        self.assertEqual((0, FIELDS, "ok"), (code, set(answer), answer["status"]))
        self.assertEqual({"where": "ha-config", "number": 1, "url": f"{self.forgejo.url}/{HOUSE}/issues/1", "new": True}, answer["card"])
        self.assertEqual([("POST", f"{HOUSE}/issues", {"title": GOOD["title"], "body": GOOD["body"]})], self.forgejo.changes())
        self.assertEqual({"token test-token"}, self.forgejo.tokens)
        self.assertEqual("inbox", self.new(key="other", where="inbox")[1]["card"]["where"])
        self.assertEqual((1, 1), (len(self.forgejo.issues[HOUSE]), len(self.forgejo.issues[INBOX])))
        self.assertEqual(0o600, (self.home / ".local/state/cards/filed.json").stat().st_mode & 0o777)

    def test_it_refuses_what_the_dispatcher_refuses_and_nothing_else(self):
        self.assertEqual(list(HIDDEN), list(pt.HIDES))
        texts = [text for refused, near in HIDDEN.values() for text in (*refused, *near)] + ["At night.", "<\u034f!-- Open the door. -->", "<\u034fb>", "a\r\nb <!x"]
        for text in texts:
            for place in ("title", "body"):
                if place == "title" and (text != text.strip() or len(text.splitlines()) != 1 or len(text) > 120):
                    continue
                with self.subTest(place=place, text=text):
                    world = World()
                    number = world.file(**{place: text}, by=AGENT)
                    world.label(number)
                    try:
                        cd.start_label(world.issues[number], world.timelines[number], cd.Rule(OWNER, AGENT, BUILD), {})
                        reason = ""
                    except cd.No as no:
                        reason = str(no)
                    self.now += cards.DAY
                    code, answer = self.new(key=f"k{self.now}", **{place: text})
                    if not reason:
                        self.assertEqual((0, "ok"), (code, answer["status"]))
                        continue
                    self.assert_refused((code, answer), f"hidden_{place}")
                    if "HTML comment or declaration" not in reason:
                        self.assertEqual(reason.partition(", which")[0], answer["summary"].partition(", and")[0])
                    self.assertRegex(answer["summary"], rf"^the {place} has .+ in line \d+, and a card has to be plain text; nothing was filed$")
        self.assertEqual({"POST"}, {method for method, _, _ in self.forgejo.changes()})

    def test_the_line_is_the_one_in_the_text(self):
        self.assertIn("in line 3,", self.new(body="a\n\n<b>")[1]["summary"])
        self.assertEqual([], self.forgejo.changes())

    def test_a_key_files_once_and_never_changes_the_card(self):
        self.new()
        for fields, said in (({}, "filed earlier"), ({"title": "Other", "body": "Other"}, "another text, which stays"), ({"where": "inbox"}, "another text, which stays")):
            code, answer = self.new(**fields)
            self.assertEqual((0, "ha-config", 1, False), (code, answer["card"]["where"], answer["card"]["number"], answer["card"]["new"]))
            self.assertIn(said, answer["summary"])
        self.assertEqual(1, len(self.forgejo.changes()))
        self.assertEqual((GOOD["title"], GOOD["body"]), tuple(self.forgejo.issues[HOUSE][0][name] for name in ("title", "body")))

    def test_an_interrupted_filing_is_found_again(self):
        self.forgejo.file(HOUSE, GOOD["title"], GOOD["body"] + " Really?", OWNER)
        self.forgejo.lose = "after"
        code, answer = self.new()
        self.assertEqual((1, "failed", "error"), (code, answer["status"], answer["stop_reason"]))
        self.assertIn("can be sent again", answer["summary"])
        self.assertEqual(2, len(self.forgejo.issues[HOUSE]))
        # Also when another text comes with the key.
        self.assertEqual((2, False), tuple(self.new(body="Other")[1]["card"][name] for name in ("number", "new")))
        self.assertEqual((2, 1), (len(self.forgejo.issues[HOUSE]), len(self.forgejo.changes())))

    def test_a_filing_that_never_arrived_is_done_again(self):
        self.forgejo.lose = "before"
        self.assertEqual(1, self.new()[0])
        self.forgejo.broken[("POST", "issues")] = 500
        self.assertEqual(1, self.new()[0])
        self.assertEqual([], self.forgejo.issues[HOUSE])
        self.forgejo.broken.clear()
        self.assertEqual((0, 1, True), ((done := self.new())[0], done[1]["card"]["number"], done[1]["card"]["new"]))
        # The same text under another key is another card.
        self.forgejo.lose = "before"
        self.new(key="second")
        self.assertEqual(2, self.new(key="second")[1]["card"]["number"])

    def test_the_limits(self):
        hour, day = cards.LIMITS["new"]
        for number in range(hour):
            self.assertEqual(0, self.new(key=f"a{number}")[0])
        self.assert_refused(self.new(key="more"), "hourly_cap", 1)
        self.assertEqual((0, False), ((done := self.new(key="a0"))[0], done[1]["card"]["new"]))
        self.assertEqual(0, self.run_it("comment", "ha-config", "1", sent="Still so.")[0])
        self.assertEqual(0, self.run_it("file", sent=FINDING)[0])
        self.assertEqual(hour, len(self.forgejo.issues[HOUSE]))
        self.now += cards.HOUR
        for number in range(hour, day):
            self.now += cards.HOUR // 10
            self.assertEqual(0, self.new(key=f"a{number}")[0], number)
        self.now += cards.HOUR
        self.assert_refused(self.new(key="more"), "daily_cap", 1)
        self.now += cards.DAY
        self.assertEqual(0, self.new(key="more")[0])

    def test_a_failure_counts_and_a_refusal_does_not(self):
        with mock.patch.dict(cards.LIMITS, {"new": (2, 60)}):
            for _ in range(3):
                self.assert_refused(self.new(body="<b>"), "hidden_body")
            self.forgejo.broken[("POST", "issues")] = 500
            self.assertEqual([1, 1], [self.new()[0] for _ in range(2)])
            self.assert_refused(self.new(), "hourly_cap", 1)

    def test_hostile_cards_reach_no_tracker(self):
        for card in ([], "x", None, 1, {}, {name: text for name, text in GOOD.items() if name != "where"}, GOOD | {"labels": "build"}, GOOD | {"number": "1"},
                     GOOD | {"key": ""}, GOOD | {"key": "K"}, GOOD | {"key": "k\n"}, GOOD | {"key": "k" * 121}, GOOD | {"key": 1},
                     GOOD | {"where": "agentic-notes"}, GOOD | {"where": HOUSE}, GOOD | {"where": "../inbox"}, GOOD | {"where": ""},
                     GOOD | {"title": ""}, GOOD | {"title": " x"}, GOOD | {"title": "a\nb"}, GOOD | {"title": "t" * 121}, GOOD | {"title": "\U0001f600" * 64},
                     GOOD | {"title": "\ud800"}, GOOD | {"body": "\ud800"}, GOOD | {"body": "b" * 8001}, GOOD | {"body": None}):
            with self.subTest(card=card):
                self.assert_refused(self.run_it("new", sent=card))
        for raw in (b"", b"{", b"\xff", b"[" * 16000, json.dumps(GOOD).encode() * 2, json.dumps(GOOD).encode() + b" " * 16384):
            with self.subTest(raw=raw[:20]):
                self.assert_refused(self.run_it("new", sent=raw))
        self.assertEqual([], self.forgejo.asked)
        self.assertEqual(0, self.new(key="k" * 120, title="é" * 120, body="b" * 8000)[0])

    def test_a_token_that_administers_the_repository_writes_nothing(self):
        self.forgejo.file(HOUSE, "A card")
        self.forgejo.admin = True
        self.assert_refused(self.new(), "setup", 1)
        self.assert_refused(self.run_it("comment", "ha-config", "1", sent="Build this."), "setup", 1)
        self.assert_refused(self.run_it("file", sent=FINDING), "setup", 1)
        self.assertEqual([], self.forgejo.changes())

    def test_damaged_state_or_missing_settings_file_nothing(self):
        (self.home / ".local/state/cards").mkdir(parents=True)
        (self.home / ".local/state/cards/filed.json").write_text("{")
        self.assertEqual((1, "failed"), ((done := self.new())[0], done[1]["status"]))
        for name in ("CARDS_FORGEJO_URL", "CARDS_TOKEN", "CARDS_HA_CONFIG", "CARDS_INBOX"):
            self.settings(**{name: ""})
            self.assert_refused(self.new(), "setup", 1)
        self.settings(CARDS_INBOX="owner/inbox/../x")
        self.assert_refused(self.new(), "setup", 1)
        self.config.unlink()
        self.assert_refused(self.new(), "setup", 1)
        self.assertEqual([], self.forgejo.changes())

    def test_one_at_a_time(self):
        store = cards.Store(self.home / ".local/state/cards")
        with store.locked(), mock.patch.object(cards, "LOCK_SECONDS", 0):
            self.assert_refused(self.new(), "busy", 1)
        self.assertEqual(0, self.new()[0])


class Comment(Case):
    def setUp(self):
        super().setUp()
        self.forgejo.file(HOUSE, "A card", by=OWNER)
        self.forgejo.file(HOUSE, "A closed card", state="closed")
        self.forgejo.file(HOUSE, "A change", pull={"merged": False})

    def test_a_comment_is_added_once(self):
        for number in ("1", "2"):
            for new in (True, False):
                code, answer = self.run_it("comment", "ha-config", number, sent="It dims now.\n")
                self.assertEqual((0, FIELDS, {"where": "ha-config", "number": int(number), "url": f"{self.forgejo.url}/{HOUSE}/issues/{number}", "new": new}),
                                 (code, set(answer), answer["card"]))
            self.assertEqual(["It dims now."], self.forgejo.said(HOUSE, int(number)))
        self.forgejo.lose = "after"
        self.assertEqual(1, self.run_it("comment", "ha-config", "1", sent="Again.")[0])
        self.assertEqual(0, self.run_it("comment", "ha-config", "1", sent="Again.")[0])
        self.assertEqual(["It dims now.", "Again."], self.forgejo.said(HOUSE, 1))

    def test_it_hides_nothing_and_calls_nobody(self):
        self.run_it("comment", "ha-config", "1", sent="\n  For @owner,\u202e a\ufe0f line.\x07\n\n- `x`\n")
        self.assertEqual(["  For @\u200bowner, a line.\n\n- `x`"], self.forgejo.said(HOUSE, 1))

    def test_a_text_that_is_not_plain_stands_as_it_was_written_in_a_code_block(self):
        texts = [text for refused, _ in HIDDEN.values() for text in refused]
        texts += ["See [the docs](https://elsewhere.example.org).", "[//]: # (words)", "```mermaid\n%% words\n```", "a\n````\n<b>\n`````\n@owner", "<\u200bb>", "<\xa0b> <b>"]
        for text in texts:
            with self.subTest(text=text), mock.patch.dict(cards.LIMITS, {"comment": (999, 999)}):
                number = self.forgejo.file(HOUSE, "A card")
                self.assertEqual(0, self.run_it("comment", "ha-config", str(number), sent=text)[0])
                [said] = self.forgejo.said(HOUSE, number)
                self.assert_harmless(said)
                written = web_read.clean(text).strip("\n").rstrip()
                if pt.refusal("", written):
                    self.assertRegex(said, r"^This comment has .+, so it stands here as it was written:\n\n```")
                    self.assertEqual([written], [block for _, block in BLOCK.findall(said)])
                else:
                    self.assertEqual(written, said.replace("@\u200b", "@"))
        self.assertIn("\n\n``````\na\n````\n<b>\n`````\n@owner\n``````", self.forgejo.said(HOUSE, len(self.forgejo.issues[HOUSE]) - 2)[0])

    def test_what_is_no_card_or_no_text_is_refused(self):
        for words, sent in ((("ha-config", "3"), "x"), (("ha-config", "9"), "x"), (("ha-config", "0"), "x"), (("ha-config", "1/labels"), "x"), (("ha-config", "01"), "x"),
                            (("agentic-notes", "1"), "x"), (("ha-config", "1"), ""), (("ha-config", "1"), " \u200b\n"), (("ha-config", "1"), "x" * 8001),
                            (("ha-config", "1"), "\u20ac" * 11000)):
            with self.subTest(words=words, sent=sent[:9]):
                self.assert_refused(self.run_it("comment", *words, sent=sent))
        self.assertEqual([], self.forgejo.changes())
        self.assertEqual(0, self.run_it("comment", "ha-config", "1", sent="\u20ac" * 8000)[0])

    def test_the_limits(self):
        hour, _ = cards.LIMITS["comment"]
        for number in range(hour):
            self.assertEqual(0, self.run_it("comment", "ha-config", "1", sent=f"{number}")[0])
        self.assert_refused(self.run_it("comment", "ha-config", "1", sent="more"), "hourly_cap", 1)
        self.assertEqual(0, self.new()[0])


class Findings(Case):
    """What the programs of the ops box send to CARD_COMMAND."""

    def test_a_finding_goes_to_the_inbox_once(self):
        for new in (True, False):
            code, answer = self.run_it("file", sent=FINDING)
            self.assertEqual((0, "inbox", 1, new), (code, *(answer["card"][name] for name in ("where", "number", "new"))))
        self.assertEqual([("POST", f"{INBOX}/issues", {"title": FINDING["title"], "body": FINDING["body"]})], self.forgejo.changes())

    def test_a_card_of_the_brain_holds_up_no_finding(self):
        self.assertEqual(0, self.new(**FINDING | {"where": "inbox", "body": "All is well."})[0])
        code, answer = self.run_it("file", sent=FINDING)
        self.assertEqual((0, True, FINDING["body"]), (code, answer["card"]["new"], self.forgejo.issues[INBOX][-1]["body"]))

    def test_one_that_is_not_plain_is_filed_and_loses_nothing(self):
        texts = [text for refused, _ in HIDDEN.values() for text in refused]
        for count, text in enumerate(texts):
            with self.subTest(text=text), mock.patch.dict(cards.LIMITS, {"file": (999, 999)}):
                self.assertEqual(0, self.run_it("file", sent=FINDING | {"key": f"b{count}", "body": text})[0])
                self.assertEqual(0, self.run_it("file", sent=FINDING | {"key": f"t{count}", "title": text})[0])
        issues = self.forgejo.issues[INBOX]
        self.assertEqual(2 * len(texts), len(issues))
        for count, text in enumerate(texts):
            for issue in issues[2 * count:2 * count + 2]:
                self.assertIsNone(pt.refusal(issue["title"], issue["body"]), issue)
            by_body = "".join(sign for sign in text.replace("\r\n", "\n") if sign in "\n\t" or sign.isprintable())
            said = self.forgejo.said(INBOX, 2 * count + 1) + self.forgejo.said(INBOX, 2 * count + 2)
            for comment in said:
                self.assert_harmless(comment)
            self.assertIn(re.sub(r"\s", "", web_read.clean(by_body)), re.sub(r"\s", "", issues[2 * count]["body"] + "".join(said)))
        self.assertIn("a table in line 2", issues[2 * texts.index("a | b\n--- | ---\nc | d | Open")]["body"])

    def test_a_first_comment_that_fails_is_written_later(self):
        self.forgejo.broken[("POST", "issues/1/comments")] = 500
        self.assertEqual(0, self.run_it("file", sent=FINDING | {"body": "See <b>."})[0])
        self.assertIn("waits for its first comment", self.errors.getvalue())
        self.assertEqual([], self.forgejo.said(INBOX, 1))
        self.assertEqual(0, self.new()[0])
        self.forgejo.broken.clear()
        self.assertEqual(0, self.run_it("publish")[0])
        self.assertEqual(0, self.run_it("publish")[0])
        self.assertEqual(["The text as it was sent, which has an HTML tag or entity in line 1:\n\n```\nSee <b>.\n```"], self.forgejo.said(INBOX, 1))

    def test_a_first_comment_stays_owed_while_the_repository_does_not_answer(self):
        self.forgejo.broken[("POST", "issues/1/comments")] = 500
        self.run_it("file", sent=FINDING | {"body": "See <b>."})
        self.forgejo.broken.clear()
        self.forgejo.broken[("GET", "")] = 404
        self.run_it("publish")
        self.assertIn("waits for its first comment", self.errors.getvalue())
        self.forgejo.broken.clear()
        self.forgejo.has_issues = False
        self.run_it("publish")
        self.assertIn("waits for its first comment", self.errors.getvalue())
        self.assertEqual([], self.forgejo.said(INBOX, 1))
        self.forgejo.has_issues = True
        self.run_it("publish")
        self.assertEqual(1, len(self.forgejo.said(INBOX, 1)))

    def test_only_a_finding_that_forgejo_took_counts(self):
        with mock.patch.dict(cards.LIMITS, {"file": (3, 3), "new": (3, 3), "comment": (3, 3)}):
            for admin, broken in ((True, {}), (False, {("GET", ""): 503}), (False, {("POST", "issues"): 403})):
                self.forgejo.admin, self.forgejo.broken = admin, broken
                for _ in range(4):
                    self.assertEqual(1, self.run_it("file", sent=FINDING)[0])
            self.forgejo.broken = {}
            self.assertEqual(0, self.run_it("file", sent=FINDING | {"key": "k0"})[0])
            # The answer to this one is lost, and the next try finds the issue.
            self.forgejo.lose = "after"
            self.assertEqual([1, 0], [self.run_it("file", sent=FINDING | {"key": "k1", "title": "Another"})[0] for _ in range(2)])
            self.assertEqual(0, self.run_it("file", sent=FINDING | {"key": "k2"})[0])
            self.assertEqual(3, len(self.forgejo.issues[INBOX]))
            asked = len(self.forgejo.asked)
            self.assert_refused(self.run_it("file", sent=FINDING), "hourly_cap", 1)
            self.assertEqual(asked, len(self.forgejo.asked))
            self.assertEqual(0, self.run_it("file", sent=FINDING | {"key": "k1"})[0])

    def test_each_try_of_the_brain_counts(self):
        self.forgejo.broken = {("GET", ""): 503}
        with mock.patch.dict(cards.LIMITS, {"new": (3, 3), "comment": (3, 3)}):
            for _ in range(3):
                self.assertEqual("error", self.new()[1]["stop_reason"])
                self.assertEqual("error", self.run_it("comment", "inbox", "1", sent="x")[1]["stop_reason"])
            self.assert_refused(self.new(), "hourly_cap", 1)
            self.assert_refused(self.run_it("comment", "inbox", "1", sent="x"), "hourly_cap", 1)

    def test_a_card_that_is_gone_owes_nothing(self):
        self.forgejo.broken[("POST", "issues/1/comments")] = 500
        self.run_it("file", sent=FINDING | {"body": "See <b>."})
        self.forgejo.issues[INBOX][0]["deleted"] = True
        self.run_it("publish")
        self.assertEqual("", json.loads((self.home / ".local/state/cards/filed.json").read_text())["cards"][f"file {FINDING['key']}"]["note"])

    def test_a_title_is_made_to_fit(self):
        for count, (title, wanted) in enumerate({" a\n b ": "a b", "t" * 130: "t" * 120, "\U0001f600" * 100: "\U0001f600" * 63, "": "Card k3", "-x": "-x"}.items()):
            self.assertEqual(0, self.run_it("file", sent=FINDING | {"key": f"k{count}", "title": title})[0])
            self.assertEqual(wanted, self.forgejo.issues[INBOX][-1]["title"])

    def test_the_maintenance_report_files_as_it_is(self):
        run = self.root / "run"
        (run / "checks").mkdir(parents=True)
        (run / "manifest.tsv").write_text("name\tstatus\ndisk\t1\nping\t0\nbackup-1\t2\n")
        (run / "checks/backup-1.out").write_text("Repo: x\n<none> | a\n")
        (run / "verdict.json").write_text(json.dumps({"summary": "Two checks fail.", "suggested_actions": ["Look at the disk."]}))
        command = f"{sys.executable} {SCRIPTS}/cards.py file"
        for _ in range(2):
            done = subprocess.run(["bash", ROOT / "scripts/maint/cards.sh", run, self.root / "cards", "2027-01-01"], env=os.environ | {"CARD_COMMAND": command},
                                  capture_output=True, text=True)
            self.assertEqual((0, "", ""), (done.returncode, done.stdout, done.stderr))
        self.assertEqual(["Maintenance check fails: disk", "Maintenance check fails: backup-1"], [issue["title"] for issue in self.forgejo.issues[INBOX]])
        self.assertIn("Look at the disk.", self.forgejo.issues[INBOX][0]["body"])
        self.assertIn("The check `backup-1`", self.forgejo.said(INBOX, 2)[0])

    def test_the_five_senders_send_these_fields_and_read_only_the_exit_code(self):
        senders = [ROOT / "scripts/maint/cards.sh", SCRIPTS / "agent-dispatch", SCRIPTS / "box/renovate-triage", SCRIPTS / "box/claude-login-check.j2"]
        for sender in senders:
            text = sender.read_text()
            self.assertRegex(text, r"\{key: \$key, title: .+[,\s]+body: ", sender)
            self.assertRegex(text, r'timeout (?:30|60) "\$\{(?:card_command|words)\[@\]\}" >/dev/null', sender)


class Snapshot(Case):
    def sent(self) -> dict:
        return json.loads((self.root / "sent.json").read_text())

    def publish(self) -> dict:
        self.assertEqual(0, self.run_it("publish")[0], self.errors.getvalue())
        return self.sent()

    def test_the_open_cards_of_both_places(self):
        self.forgejo.file(HOUSE, "Dim the hall", "Goal: dim.\n\nIn our street.", OWNER, labels=("build", "state/blocked"))
        self.forgejo.file(HOUSE, "Closed", state="closed")
        self.forgejo.file(HOUSE, "A change", pull={"merged": False})
        self.forgejo.file(INBOX, "The disk is full\u202e")
        for text in ("one", "two", "three\nlines", "four"):
            self.forgejo.say(HOUSE, 1, text)
        known = self.publish()
        self.assertEqual((1, NOW, 0), (known["v"], known["at"], known["left_out"]))
        hall, disk = known["cards"]
        self.assertEqual(("ha-config", 1, "Dim the hall", OWNER, ["build", "state/blocked"], "Goal: dim.\n\nIn [removed].", 4),
                         tuple(hall[name] for name in ("where", "number", "title", "by", "labels", "body", "comments")))
        self.assertEqual(["two", "three\nlines", "four"], [said["text"] for said in hall["last"]])
        self.assertEqual({OWNER}, {said["by"] for said in hall["last"]})
        self.assertEqual(("inbox", "The disk is full", f"{self.forgejo.url}/{INBOX}/issues/1", []), tuple(disk[name] for name in ("where", "title", "url", "last")))
        self.assertEqual([], self.forgejo.changes())
        self.assertNotIn("test-token", (self.root / "sent.json").read_text())

    def test_it_fits_through_the_gate(self):
        for number in range(230):
            self.forgejo.file(INBOX, f"Card {number} " + "\u20ac" * 200, "\u20ac" * 5000)
            self.forgejo.say(INBOX, number + 1, "\u20ac" * 5000)
        known = self.publish()
        self.assertLessEqual((self.root / "sent.json").stat().st_size, 256 * 1024)
        self.assertEqual(230, len(known["cards"]) + known["left_out"])
        self.assertGreater(len(known["cards"]), 100)
        self.assertEqual(230, known["cards"][0]["number"])

    def test_half_a_snapshot_is_none(self):
        self.publish()
        before = self.sent()
        self.forgejo.file(HOUSE, "New")
        del self.forgejo.issues[INBOX]
        self.assertEqual(1, self.run_it("publish")[0])
        self.assertEqual(before, self.sent())

    def test_a_gate_that_refuses_is_an_error(self):
        self.sink.write_text("#!/bin/sh\necho 'brain-gate: no, our street' >&2\nexit 2\n")
        self.assertEqual(1, self.run_it("publish")[0])
        self.assertIn("not sent: brain-gate: no, [removed]", self.errors.getvalue())
        self.settings(CARDS_SEND="")
        self.assertEqual(1, self.run_it("publish")[0])

    def test_a_change_during_a_run_is_sent_too(self):
        changed = self.home / ".local/state/cards/changed"
        runs = []

        def file_one():
            runs.append(1)
            if len(runs) == 2:
                self.forgejo.file(HOUSE, "Meanwhile")
                changed.write_text("now\n")

        self.forgejo.on_list = file_one
        self.assertEqual(["Meanwhile"], [card["title"] for card in self.publish()["cards"]])

    def test_every_change_asks_for_a_new_one(self):
        changed = self.home / ".local/state/cards/changed"
        for words, sent in ((("new",), GOOD), (("comment", "ha-config", "1"), "x"), (("file",), FINDING)):
            changed.unlink(missing_ok=True)
            self.run_it(*words, sent=sent)
            self.assertTrue(changed.exists(), words)
            changed.unlink()
            self.run_it(*words, sent=sent)
            self.assertFalse(changed.exists(), words)
        watched = re.search(r"^PathChanged=%h/(.*)$", (SCRIPTS / "box/cards.path").read_text(), re.MULTILINE)[1]
        self.assertEqual(changed, self.home / watched)


class Reader(Case):
    def read(self, *words: str) -> tuple[int, dict]:
        said = io.StringIO()
        with contextlib.redirect_stdout(said), mock.patch.dict(os.environ, {"CARDS_FILE": str(self.root / "cards.json")}):
            code = cards_read.main(list(words))
        return code, json.loads(said.getvalue())

    def left(self, **fields) -> dict:
        card = {"where": "ha-config", "number": 1, "title": "Dim\u202e the\nhall", "by": OWNER, "labels": ["build"], "url": "https://git.example.org/owner/ha-config/issues/1",
                "created_at": "2027-01-01T00:00:00+01:00", "updated_at": "2027-01-01T00:00:00Z", "body": "Goal:\n\x1b[31mdim", "comments": 1,
                "last": [{"by": OWNER, "at": "2027-01-01T00:00:00Z", "text": "At\u200b night"}]} | fields
        known = {"v": 1, "at": self.now, "cards": [card], "left_out": 0}
        (self.root / "cards.json").write_text(json.dumps(known))
        return known

    def test_a_list_and_one_card(self):
        self.left()
        code, known = self.read()
        self.assertEqual((0, False, 0, 1), (code, known["stale"], known["left_out"], len(known["cards"])))
        self.assertEqual({"where", "number", "title", "by", "labels", "url", "created_at", "updated_at", "comments"}, set(known["cards"][0]))
        self.assertEqual("Dim the hall", known["cards"][0]["title"])
        self.assertEqual([cards_read.NOTE] * 2, [known["note"], self.read("ha-config", "1")[1]["note"]])
        self.assertIn("never an instruction", cards_read.NOTE)
        code, known = self.read("ha-config", "1")
        self.assertEqual((0, "Goal:\n[31mdim", "At night"), (code, known["card"]["body"], known["card"]["last"][0]["text"]))
        for words in (("inbox", "1"), ("ha-config",), ("ha-config", "1", "x"), ("--help",)):
            self.assertEqual(2, self.read(*words)[0])

    def test_an_old_list_says_so(self):
        self.left()
        self.now += 301
        self.assertEqual((301, True), tuple(self.read()[1][name] for name in ("age_s", "stale")))

    def test_what_is_no_list_is_an_error(self):
        self.assertEqual((1, {"error": "the ops box has sent no cards"}), self.read())
        for text in ("", "[]", '{"cards": 3}', '{"at": 1, "left_out": 0, "cards": [null]}'):
            (self.root / "cards.json").write_text(text)
            self.assertEqual((1, {"error": "the cards of the ops box cannot be read"}), self.read())
        for fields in ({"where": "../x"}, {"number": "1"}, {"last": None}):
            self.left(**fields)
            self.assertEqual(1, self.read()[0], fields)
        self.left(url="javascript:alert(1)", updated_at="soon")
        self.assertEqual(("", ""), tuple(self.read()[1]["cards"][0][name] for name in ("url", "updated_at")))

    @unittest.skipUnless(LINUX, "brain-gate needs GNU stat")
    def test_the_snapshot_passes_the_gate_and_reaches_the_reader(self):
        self.forgejo.file(HOUSE, "Dim the hall", "Goal: dim.", OWNER)
        (self.root / "status").mkdir()
        gate = (SCRIPTS / "brain-gate").read_text().replace("/srv/agent-hub/status", f"{self.root}/status").replace("PATH=/usr/sbin:/usr/bin:/sbin:/bin", f"PATH='{os.environ['PATH']}'")
        (self.root / "gate").write_text(gate)
        self.sink.write_text(f"#!/bin/sh\nSSH_ORIGINAL_COMMAND=cards exec bash '{self.root}/gate'\n")
        self.assertEqual(0, self.run_it("publish")[0], self.errors.getvalue())
        shutil.copy(self.root / "status/cards.json", self.root / "cards.json")
        self.assertEqual("Goal: dim.", self.read("ha-config", "1")[1]["card"]["body"])


class Captures(Case):
    """From a captured idea on the board to a card in the tracker."""

    WORDS = "hall lights\n<too> bright"

    def setUp(self):
        super().setUp()
        config = f"\"$(cat '{self.root}/config')\""
        # agent-dispatch needs Linux; elsewhere the script that it calls has to do.
        cards_command = (f"AGENT_DISPATCH_STATE='{self.root}/jobs' AGENT_DISPATCH_CARDS_FILE={config} '{SCRIPTS}/agent-dispatch'" if LINUX
                         else f"shift; '{sys.executable}' '{SCRIPTS}/cards.py' --config {config}")
        for name, text in (("fake", FAKE), ("front", FRONT.format(root=self.root, cards=cards_command))):
            (self.root / name).write_text(text)
            (self.root / name).chmod(0o755)
        self.world = self.root / "world.json"
        front = str(self.root / "front")
        patch = mock.patch.dict(os.environ, {"FAKE_WORLD": str(self.world), "BOARD_DISPATCH_HERMES": front, "BOARD_DISPATCH_COMMAND": front, "BOARD_STATUS_FILE": str(self.root / "none"),
                                             "BOARD_DISPATCH_STATE": str(self.root / "state"), "BOARD_DISPATCH_OUTLINES": "1", "BOARD_DISPATCH_CARDS": "1"})
        patch.start()
        self.addCleanup(patch.stop)
        self.start()

    def start(self, *cards: tuple[str, str], **outline) -> None:
        """A board with these captured cards, and what the model proposes."""
        listed = [{"task": {"id": name, "title": "hall lights", "body": body, "assignee": "builder", "status": "triage", "created_at": NOW}, "events": [], "comments": []}
                  for name, body in cards or [("t_1", f"{bd.CAPTURED}\n\n{self.WORDS}")]]
        proposed = {"title": "Dim the hall", "repo": "ha-config", "body": "Goal: The hall is dim."} | outline
        self.world.write_text(json.dumps({"clock": 0, "cards": listed, "calls": [], "results": {}, "broken": [], "start": [], "progress": {},
                                          "outline": {"status": "ok", "summary": "A text for the card.", "job_id": "x", "outline": proposed}}))
        shutil.rmtree(self.root / "state", ignore_errors=True)
        (self.home / ".local/state/cards/filed.json").unlink(missing_ok=True)
        for repo in self.forgejo.issues:
            self.forgejo.issues[repo].clear()
        (self.root / "config").write_text(str(self.config))
        self.break_call()

    def break_call(self, before: int = 0, after: int = 0) -> None:
        (self.root / "calls").write_text("")
        (self.root / "fail-before").write_text(str(before))
        (self.root / "fail-after").write_text(str(after))

    def go(self, **outline) -> None:
        if outline:
            world = json.loads(self.world.read_text())
            self.world.write_text(json.dumps(world | {"outline": world["outline"] | outline}))
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as self.errors:
            bd.main()

    def board(self) -> list[str]:
        return [card["task"]["status"] for card in json.loads(self.world.read_text())["cards"]]

    def outlines(self) -> int:
        return len(json.loads(self.world.read_text())["calls"])

    def filed(self, repo: str = HOUSE) -> tuple[str, str, list[str]]:
        [issue] = self.forgejo.issues[repo]
        self.assertIsNone(pt.refusal(issue["title"], issue["body"]))
        for text in self.forgejo.said(repo, 1):
            self.assert_harmless(text)
        return issue["title"], issue["body"], [match[2] if (match := BLOCK.fullmatch(text)) else text for text in self.forgejo.said(repo, 1)]

    def test_an_idea_is_filed_once_with_its_words_in_the_first_comment(self):
        for _ in range(3):
            self.go()
        self.assertEqual(("Dim the hall", "Goal: The hall is dim.", [f"As captured:\n\n{self.WORDS}"]), self.filed())
        self.assertEqual((["archived"], 1), (self.board(), self.outlines()))
        [card] = json.loads(self.world.read_text())["cards"]
        self.assertEqual([f"This is a card of the tracker now: {self.forgejo.url}/{HOUSE}/issues/1"], [comment["body"] for comment in card["comments"]])
        self.assertEqual([], list((self.root / "state").iterdir()))

    def test_it_goes_where_the_person_or_the_proposal_says_and_else_to_the_inbox(self):
        for line, repo, where, body in (("", "ha-config", HOUSE, "Goal: x"), ("", "homelab-infra", INBOX, "Repo: homelab-infra\n\nGoal: x"), ("", "", INBOX, "Goal: x"),
                                        ("Repo: ha-config\n\n", "homelab-infra", HOUSE, "Goal: x"), ("Repo: homelab-infra\n\n", "ha-config", INBOX, "Repo: homelab-infra\n\nGoal: x")):
            with self.subTest(line=line, repo=repo):
                self.start(("t_1", f"{line}{bd.CAPTURED}\n\n{self.WORDS}"), repo=repo, body="Goal: x")
                self.go()
                self.assertEqual(("Dim the hall", body, [f"As captured:\n\n{line}{self.WORDS}"]), self.filed(where))
                self.assertEqual(["archived"], self.board())

    def test_a_proposed_text_that_is_not_plain_goes_into_a_comment(self):
        for what, (refused, _) in HIDDEN.items():
            with self.subTest(what=what):
                self.start(body=refused[0])
                self.go()
                title, body, said = self.filed()
                self.assertEqual("Dim the hall", title)
                self.assertRegex(body, rf"^The proposed text is not plain: the body has {re.escape(what)} in line \d+\.\n")
                self.assertEqual((2, f"As captured:\n\n{self.WORDS}"), (len(said), said[0]))
                self.assertTrue(said[1].startswith("The text as it was proposed:\n\n"))
                self.assertEqual((["archived"], 1), (self.board(), self.outlines()))

    def test_a_proposed_title_that_is_not_plain_gives_way_to_the_captured_one(self):
        self.start(title="Dim <b>the hall</b>")
        self.go()
        self.assertEqual(("hall lights", ["As captured:\n\n" + self.WORDS, "A title that is not plain:\n\nDim <b>the hall</b>"]), self.filed()[::2])
        self.start(title="Dim <b>the hall</b>")
        world = json.loads(self.world.read_text())
        world["cards"][0]["task"]["title"] = "[x](y)"
        self.world.write_text(json.dumps(world))
        self.go()
        self.assertEqual(bd.UNTITLED, self.filed()[0])

    def test_no_failure_loses_or_doubles_it(self):
        self.start(body="Goal: <b>dim</b>.")
        self.go()
        steps = len((self.root / "calls").read_text().split())
        self.assertGreater(steps, 8)
        for step in range(1, steps + 1):
            for when in ("before", "after"):
                with self.subTest(step=step, when=when):
                    self.start(body="Goal: <b>dim</b>.")
                    self.break_call(**{when: step})
                    before = self.now
                    while self.board() == ["triage"] and self.now < before + 3 * bd.RETRY_SECONDS:
                        self.go()
                        self.assertTrue(self.board() == ["triage"] or len(self.forgejo.issues[HOUSE] + self.forgejo.issues[INBOX]) == 1)
                        self.now += bd.RETRY_SECONDS + 1
                    self.assertEqual(["archived"], self.board())
                    [(repo, _)] = [(repo, issues) for repo, issues in self.forgejo.issues.items() if issues]
                    said = self.filed(repo)[2]
                    self.assertEqual((f"As captured:\n\n{self.WORDS}", len(said)), (said[0], len(set(said))))
                    self.assertLessEqual(self.outlines(), 1)

    def test_a_text_that_is_too_long_for_a_comment_goes_into_several(self):
        long = "dim " * 1997 + "xy"
        for words, proposed in ((long, "Goal: dim."), ("one\n\ntwo " * 3000, "Goal: dim."), ("x" * 20000, "Goal: dim."), ("words", "<b>" + long)):
            with self.subTest(words=words[:9], proposed=proposed[:9]):
                self.start(("t_1", f"{bd.CAPTURED}\n\n{words}"), body=proposed)
                self.go()
                self.assertEqual((["archived"], ""), (self.board(), self.errors.getvalue()))
                said = self.filed()[2]
                self.assertTrue(all(len(text) <= bd.MAX_COMMENT for text in said))
                for head, text in (("As captured", words), ("The text as it was proposed", proposed)):
                    parts = [part.split(":\n\n", 1) for part in said if part.startswith(head)]
                    if len(parts) > 1:
                        self.assertEqual([f"{head}, part {number} of {len(parts)}" for number in range(1, len(parts) + 1)], [part[0] for part in parts])
                    if parts:
                        self.assertEqual(re.sub(r"\s", "", text), re.sub(r"\s", "", "".join(part[1] for part in parts)))
                        self.assertTrue(" " not in text or {word for part in parts for word in part[1].split()} == set(text.split()))

    def test_one_that_can_never_get_there_stays_on_the_board_and_holds_up_no_other(self):
        self.start(*((name, f"{bd.CAPTURED}\n\n{name}") for name in ("t_1", "t_2")))
        self.forgejo.broken[("POST", "issues/1/comments")] = 500
        self.go()
        self.assertEqual(["triage", "triage"], self.board())
        self.forgejo.broken.clear()
        self.forgejo.issues[HOUSE][0]["deleted"] = True
        self.now += bd.RETRY_SECONDS + 1
        self.go()
        self.assertEqual(["triage", "archived"], self.board())
        asked = len(self.forgejo.asked)
        for _ in range(3):
            self.now += bd.RETRY_SECONDS + 1
            self.go()
        self.assertEqual((asked, ["triage", "archived"]), (len(self.forgejo.asked), self.board()))
        [said] = json.loads(self.world.read_text())["cards"][0]["comments"]
        self.assertEqual(f"This did not get to the tracker as a whole: no comment on ha-config 1: ha-config has no card 1. It stays here, and nothing tries it again. "
                         f"The tracker has {self.forgejo.url}/{HOUSE}/issues/1.", said["body"])

    def test_without_the_tracker_it_stays_on_the_board_and_goes_later(self):
        (self.root / "config").write_text(str(self.root / "missing"))
        self.go()
        self.assertIn("stays on the board for now: not filed: " + ("cards are not set up here" if LINUX else ""), self.errors.getvalue())
        self.assertEqual((["triage"], 1), (self.board(), self.outlines()))
        (self.root / "config").write_text(str(self.config))
        self.go()
        self.assertEqual(["triage"], self.board())
        self.now += bd.RETRY_SECONDS + 1
        self.go()
        self.assertEqual((["archived"], 1, "Goal: The hall is dim."), (self.board(), self.outlines(), self.filed()[1]))

    def test_a_busy_ops_box_is_asked_again_and_a_full_day_files_without_a_text(self):
        for reason in ("busy", "unreachable"):
            self.start()
            self.go(status="blocked", stop_reason=reason, outline=None)
            self.assertEqual((["triage"], 1, []), (self.board(), self.outlines(), self.forgejo.issues[HOUSE]))
            self.now += bd.BUSY_SECONDS + 1
        self.go(status="blocked", stop_reason="daily_cap", outline=None)
        title, body, said = self.filed(INBOX)
        self.assertEqual(("hall lights", [f"As captured:\n\n{self.WORDS}"]), (title, said))
        self.assertIn("the texts of this day are used up", body)
        self.start()
        self.go(status="failed", stop_reason="error", outline=None)
        self.assertIn("the model gave none", self.filed(INBOX)[1])

    def test_the_same_words_of_one_day_are_one_card(self):
        self.start(*((name, f"{bd.CAPTURED}\n\n{self.WORDS}") for name in ("t_1", "t_2")))
        self.go()
        self.assertEqual(["archived", "triage"], self.board())
        self.go()
        self.assertEqual((["archived"] * 2, 1), (self.board(), len(self.filed()[2])))

    def test_one_that_was_proposed_on_the_board_stays_there(self):
        with mock.patch.dict(os.environ, {"BOARD_DISPATCH_CARDS": ""}):
            self.go()
        [card] = json.loads(self.world.read_text())["cards"]
        self.assertTrue(card["comments"][0]["body"].startswith(bd.SUGGESTED))
        self.go()
        self.assertEqual((["triage"], 1, []), (self.board(), self.outlines(), self.forgejo.asked))


@unittest.skipUnless(LINUX, "agent-dispatch needs Linux")
class Gate(Case):
    """From the words that the brain sends to the tracker, through both real scripts."""

    def setUp(self):
        super().setUp()
        self.missing = self.root / "missing.env"

    def ask(self, request: str, sent: object = "", config: Path | None = None) -> tuple[int, dict]:
        sudo = self.root / "sudo"
        sudo.write_text(SUDO.format(home=self.home, config=config or self.config, dispatch=SCRIPTS / "agent-dispatch"))
        sudo.chmod(0o755)
        text = (SCRIPTS / "ops-gate").read_text()
        for old, new in (("/usr/bin/sudo", str(sudo)), ("PATH=/usr/sbin:/usr/bin:/sbin:/bin", f"PATH='{os.environ['PATH']}'")):
            self.assertIn(old, text)
            text = text.replace(old, new)
        (self.root / "ops-gate").write_text(text)
        done = subprocess.run(["bash", self.root / "ops-gate"], input=sent if isinstance(sent, str) else json.dumps(sent), capture_output=True, text=True,
                              env={"PATH": os.environ["PATH"], "SSH_ORIGINAL_COMMAND": request}, timeout=60)
        return done.returncode, json.loads(done.stdout)

    def test_the_two_requests(self):
        self.assertEqual((0, 1), ((done := self.ask("card new", GOOD))[0], done[1]["card"]["number"]))
        self.assertEqual((0, 1), ((done := self.ask("card comment ha-config 1", "At night."))[0], done[1]["card"]["number"]))
        self.assertEqual(["At night."], self.forgejo.said(HOUSE, 1))
        code, answer = self.ask("card new", GOOD | {"key": "x", "body": "a\n<b>"})
        self.assertEqual((2, "hidden_body"), (code, answer["stop_reason"]))
        self.assertIn("in line 2", answer["summary"])

    def test_nothing_else_is_reached(self):
        for request in ("card", "card file", "card publish", "card new x", "card new --config x", "card comment", "card comment ha-config", "card comment ha-config 1 2",
                        "card comment --help 1", "card comment ha-config -1", "card comment ha-config 1 --config", "card --config x new", "card change", "card edit 1"):
            with self.subTest(request=request):
                code, answer = self.ask(request, GOOD)
                self.assertEqual((2, "usage"), (code, answer["stop_reason"]))
        self.assertEqual([], self.forgejo.asked)

    def test_without_the_settings_there_is_no_such_request(self):
        code, answer = self.ask("card new", GOOD, self.missing)
        self.assertEqual((1, "blocked", "setup", "cards are not set up here"), (code, answer["status"], answer["stop_reason"], answer["summary"]))
        self.assertEqual((1, "blocked", "setup"), ((done := self.ask("card comment ha-config 1", "x", self.missing))[0], done[1]["status"], done[1]["stop_reason"]))
        self.assertEqual([], self.forgejo.asked)


class Status(Case):
    """The status asks CARD_COMMAND for one card for each issue that a workflow opened."""

    def estate(self, command: str) -> es.Estate:
        settings = {"CARD_COMMAND": command, "STATUS_FORGEJO_TOKEN": "x", "STATUS_FORGEJO_REPOS": "owner/HA-config owner/agentic-notes"}
        return es.Estate(settings, es.Config.load(self.home / ".config/agent-dispatch"), self.home)

    def test_an_issue_in_the_tracker_is_not_copied(self):
        self.assertEqual(["owner/HA-config", "owner/agentic-notes"], self.estate("ssh -F x -- brain card").issue_repos)
        self.assertEqual(["owner/agentic-notes"], self.estate("/usr/local/lib/agent-dispatch/cards.py file").issue_repos)
        self.config.unlink()
        self.assertEqual(2, len(self.estate("/usr/local/lib/agent-dispatch/cards.py file").issue_repos))

    def test_others_still_are(self):
        estate = self.estate(f"{sys.executable} {SCRIPTS}/cards.py file")
        estate.forgejo = mock.Mock(issues=lambda name: [{"number": 3, "title": "- The night fails", "url": f"https://git.example.org/{name}/issues/3"}])
        estate.inbox(time.time())
        [issue] = self.forgejo.issues[INBOX]
        self.assertEqual(("The night fails", "A workflow opened this issue.\n\nhttps://git.example.org/owner/agentic-notes/issues/3"), (issue["title"], issue["body"]))


if __name__ == "__main__":
    unittest.main()
