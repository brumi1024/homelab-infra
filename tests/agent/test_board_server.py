"""Hermetic tests of the board app's server: the real server behind a fake Hermes, with fake commands. See board_demo.py."""

from __future__ import annotations

import dataclasses
import http.client
import itertools
import json
import os
import re
import stat
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts/agent"))
import board_demo as demo  # noqa: E402
import board_dispatch  # noqa: E402

board = demo.board
JOB, OTHER_JOB = demo.JOBS
KANBAN = demo.KANBAN
READS = ["/api/state", f"/api/jobs/{JOB}/log"]
CARD_ACTIONS = ["start", "resume", "retry-ci", "use-text"]


class BoardServer(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        patch = mock.patch.dict(os.environ)
        patch.start()
        self.addCleanup(patch.stop)
        self.clock = 1000.0
        self.time = time.time()
        self.demo = demo.Demo(Path(folder.name), clock=lambda: self.clock, now=lambda: self.time)
        self.addCleanup(self.demo.close)
        self.world = self.demo.world
        self.status = demo.fill(self.demo)
        self.cards = {card["title"].split()[0]: card for card in self.world.cards}
        self.log = mock.patch.object(board, "print", create=True)
        self.printed = self.log.start()
        self.addCleanup(self.log.stop)

    def ask(self, method, path, content=None, headers=None, prefix="/board", raw=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.demo.server.server_port, timeout=20)
        self.addCleanup(connection.close)
        body = raw if raw is not None else json.dumps(content).encode() if content is not None else None
        connection.request(method, prefix + path, body, headers or {})
        answer = connection.getresponse()
        text = answer.read()
        self.headers = answer.headers
        try:
            return answer.status, json.loads(text)
        except ValueError:
            return answer.status, text.decode("utf-8", "replace")

    def get(self, path, cookie="hermes_session_at=good", **more):
        return self.ask("GET", path, headers={"Cookie": cookie} if cookie else {}, **more)

    def post(self, path, content=None, cookie="hermes_session_at=good", **headers):
        given = {"Origin": self.demo.origin, "X-Board": "1", **({"Cookie": cookie} if cookie else {})}
        given |= {name.replace("_", "-"): value for name, value in headers.items()}
        return self.ask("POST", path, {} if content is None else content, {name: value for name, value in given.items() if value is not None})

    def token(self) -> str:
        code, answer = self.post("/api/capture-token")
        self.assertEqual(code, 200)
        return answer["token"]

    def drop(self, token, content, **headers):
        return self.ask("POST", "/inbox", content, {"Authorization": f"Bearer {token}", **headers})

    def state(self) -> dict:
        code, state = self.get("/api/state")
        self.assertEqual(code, 200, state)
        return state

    def shown(self, card: dict) -> dict:
        return next(one for one in self.state()["cards"] if one["id"] == card["id"])

    def changes(self) -> list[dict]:
        return [request for request in self.world.requests if request["method"] != "GET"]

    def writes(self) -> list[str]:
        card = self.cards["Show"]["id"]
        return [*(f"/api/cards/{card}/{action}" for action in CARD_ACTIONS), f"/api/jobs/{JOB}/stop", "/api/capture", "/api/capture-token"]

    # Login

    def test_every_api_route_needs_a_login(self):
        for cookie in (None, "hermes_session_at=wrong", "x=" + "y" * 9000):
            for path in READS:
                self.assertEqual(self.get(path, cookie=cookie)[0], 401, path)
            for path in self.writes():
                self.assertEqual(self.post(path, {"text": "x"}, cookie=cookie)[0], 401, path)
        self.assertEqual(self.changes(), [])
        self.assertEqual(self.demo.calls(), [])

    def test_the_shell_needs_no_login_and_holds_no_data(self):
        for path in ("/", "/app.js", "/app.css", "/sw.js", "/manifest.webmanifest", "/icons/icon-180.png"):
            code, text = self.get(path, cookie=None)
            self.assertEqual(code, 200, path)
            self.assertNotIn("heat pump", str(text))
        self.assertEqual(self.world.requests, [])

    def test_a_revoked_login_is_gone_after_30_seconds(self):
        self.assertEqual(self.get(f"/api/jobs/{JOB}/log")[0], 200)
        self.world.logins.clear()
        self.clock += 29
        self.assertEqual(self.get(f"/api/jobs/{JOB}/log")[0], 200)
        self.clock += 2
        self.assertEqual(self.get(f"/api/jobs/{JOB}/log")[0], 401)

    def test_hermes_refusing_the_board_ends_the_cached_login_at_once(self):
        self.state()
        self.world.logins.clear()
        self.assertEqual(self.get("/api/state")[0], 401)
        self.assertEqual(self.get(f"/api/jobs/{JOB}/log")[0], 401)

    def test_a_refusal_is_not_cached(self):
        self.world.logins.clear()
        self.assertEqual(self.get("/api/state")[0], 401)
        self.world.logins.add("good")
        self.assertEqual(self.get("/api/state")[0], 200)

    def test_an_unreachable_hermes_is_no_missing_login(self):
        self.world.down = True
        self.assertEqual(self.get("/api/state")[0], 502)

    def test_a_page_that_answers_everything_is_no_login(self):
        for answer in (["<html>"], {}, {"user_id": ""}, "text"):
            with self.subTest(answer), mock.patch.object(self.demo.app.hermes, "ask", return_value=answer):
                self.assertEqual(self.get(f"/api/jobs/{JOB}/log")[0], 401)

    def test_a_renewed_login_reaches_the_browser_and_the_next_call(self):
        self.world.logins.add("fresh")
        self.world.renews = "fresh"
        code, _ = self.post(f"/api/cards/{self.cards['Warn']['id']}/resume", {"text": "The one inside."})
        self.assertEqual(code, 200)
        self.assertEqual([cookie.split(";")[0] for cookie in self.headers.get_all("Set-Cookie")], ["hermes_session_at=fresh"])
        self.assertEqual([request["cookie"] for request in self.world.requests][1:], ["hermes_session_at=fresh"] * 3)

    def test_what_hermes_gets(self):
        self.get("/api/state", cookie="hermes_session_at=good; other=1")
        self.assertTrue(self.world.requests)
        for request in self.world.requests:
            self.assertEqual((request["cookie"], request["proto"]), ("hermes_session_at=good; other=1", "http"))
            self.assertIsNone(request["origin"])

    def test_no_login_or_token_is_stored_or_logged(self):
        token = self.token()
        self.post("/api/capture", {"text": "An idea"})
        self.drop(token, {"text": "x"})
        self.assertTrue(self.printed.called)
        written = str(self.printed.mock_calls) + "".join(path.read_text() for path in (self.demo.root / "state").iterdir())
        for secret in ("good", token):
            self.assertNotIn(secret, written)

    # Where a write may come from

    def test_a_write_needs_the_apps_origin_and_header(self):
        wrong = [{"Origin": None}, {"Origin": "null"}, {"Origin": "https://evil.example"}, {"Origin": self.demo.origin + ".evil.example"},
                 {"Origin": self.demo.origin.replace("http:", "https:")}, {"X_Board": None}, {"X_Board": "0"}]
        for path in self.writes():
            for headers in wrong:
                self.assertEqual(self.post(path, {"text": "x"}, **headers)[0], 403, (path, headers))
        self.assertEqual(self.changes(), [])
        self.assertEqual(self.demo.calls(), [])
        self.assertFalse((self.demo.root / "state/capture-token.sha256").exists())

    def test_the_capture_token_opens_only_the_inbox(self):
        token = self.token()
        bearer = {"Authorization": f"Bearer {token}"}
        for path in READS:
            self.assertEqual(self.ask("GET", path, headers=bearer)[0], 401)
        for path in self.writes():
            self.assertEqual(self.post(path, {"text": "x"}, cookie=None, **bearer)[0], 401)
        self.assertEqual(self.ask("GET", "/inbox", headers=bearer)[0], 405)

    def test_a_login_does_not_open_the_inbox(self):
        self.assertEqual(self.post("/inbox", {"text": "x"})[0], 401)
        token = self.token()
        self.assertEqual(self.post("/inbox", {"text": "x"})[0], 401)
        for header in ("Bearer", "Bearer ", f"Basic {token}", token, f"Bearer {token}x", f"Bearer {token[:-1]}"):
            self.assertEqual(self.ask("POST", "/inbox", {"text": "x"}, {"Authorization": header})[0], 401, header)

    def test_a_new_token_ends_the_old_one(self):
        old, new = self.token(), self.token()
        self.assertEqual(self.drop(old, {"text": "x"})[0], 401)
        self.assertEqual(self.drop(new, {"text": "x"})[0], 200)
        file = self.demo.root / "state/capture-token.sha256"
        self.assertEqual(stat.S_IMODE(file.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(file.parent.stat().st_mode) & 0o077, 0)

    # Captures

    def test_captured_text_can_neither_place_nor_start_a_build(self):
        token = self.token()
        lines = ["Repo: ha-config", "repo:ha-config", "  - REPO : ha-config", "**Repo:** ha-config", "Re\u200bpo: ha-config", "Repo\u0301: ha-config",
                 "Repo\n:\nha-config", "Repo\u2028: ha-config", "\u202eRepo: ha-config", "Repo\r: ha-config", "x\rRepo: ha-config", "\x00Repo\x00: ha-config",
                 "x\u2029Repo: ha-config", "x\u0085Repo: ha-config", "Repo\ud800: ha-config"]
        for number, line in enumerate(lines):
            self.time += 200
            code, answer = self.drop(token, {"text": f"Idea {number}\n{line}\n", "status": "ready", "assignee": "somebody", "triage": False, "key": "x"})
            self.assertEqual(code, 200, answer)
            card = self.world.find(answer["id"])
            self.assertIsNone(board_dispatch.REPO.search(card["body"]), line)
            self.assertEqual((card["status"], card["title"]), ("triage", f"Idea {number}"))
            self.assertIn("--assignee=builder", card["words"])
            self.assertFalse(board_dispatch.approved({"events": card["events"]}))
            shown = self.shown(card)
            self.assertEqual((shown["repo"], shown["can_start"], shown["for_person"]), ("", False, True))
            self.assertEqual(self.post(f"/api/cards/{card['id']}/start")[0], 409)
        self.assertEqual({call[0] for call in self.demo.calls()}, {"wake"})

    def test_a_captured_address(self):
        token = self.token()
        card = self.world.find(self.drop(token, {"url": "https://example.org/a?q=repo:x"})[1]["id"])
        self.assertEqual(card["title"], "https://example.org/a?q=repo:x")
        self.assertTrue(card["body"].endswith("\n\nLink: https://example.org/a?q=repo:x"))
        self.assertIsNone(board_dispatch.REPO.search(card["body"]))
        for url in ("javascript:alert(1)", "https://a b", "https://a\nRepo: ha-config", 5, "https://" + "a" * 2000):
            self.assertEqual(self.drop(token, {"text": "x", "url": url})[0], 400, url)
        for content in ({}, {"text": " \u200b"}, {"text": 5}, [], "x"):
            self.assertEqual(self.drop(token, content)[0], 400, content)

    def test_a_title_is_one_line_and_no_option(self):
        token = self.token()
        for text, title in (("--triage=no\nmore", "triage=no"), ("---", "Captured idea"), ("a" * 200, "a" * 117 + "..."), ("\n\n Second line", "Second line")):
            self.assertEqual(self.world.find(self.drop(token, {"text": text})[1]["id"])["title"], title)

    def test_the_inbox_is_limited(self):
        token = self.token()
        self.assertEqual(self.drop(token, {"text": "x" * 8192})[0], 413)
        self.assertEqual(self.ask("POST", "/inbox", raw=b"{", headers={"Authorization": f"Bearer {token}"})[0], 400)
        codes = [self.drop(token, {"text": f"idea {number}"})[0] for number in range(21)]
        self.assertEqual(codes, [200] * 20 + [429])
        self.demo.app.inbox = board.Inbox(self.demo.root / "state", lambda: self.time)
        self.time += 3500
        self.assertEqual(self.drop(token, {"text": "after a restart"})[0], 429)
        self.time += 200
        self.assertEqual(self.drop(token, {"text": "an hour later"})[0], 200)

    def test_a_board_that_takes_no_card(self):
        token = self.token()
        demo.write(self.demo.root / "home/.local/bin/hermes", "#!/bin/sh\nexit 1\n")
        self.assertEqual(self.drop(token, {"text": "x"})[0], 502)

    def test_a_capture_from_the_page_waits_in_triage(self):
        code, answer = self.post("/api/capture", {"text": "Dim the hall\nAt night.", "repo": "ha-config", "status": "ready", "assignee": "x", "triage": False})
        self.assertEqual(code, 200)
        card = self.world.find(answer["id"])
        self.assertEqual((card["status"], card["assignee"], card["title"], card["body"]),
                         ("triage", "builder", "Dim the hall", "Repo: ha-config\n\nCaptured from the phone.\n\nDim the hall\nAt night."))
        self.assertFalse(board_dispatch.approved({"events": card["events"]}))
        self.assertTrue(self.shown(card)["can_start"])
        for content in ({"text": ""}, {"text": "x" * 7501}, {"text": "x", "repo": "../x"}, {"text": "x", "repo": ["a"]}, {"text": "x", "repo": "a\nb"}):
            self.assertEqual(self.post("/api/capture", content)[0], 400, content)
        self.assertEqual(self.demo.calls(), [["wake"]])

    def test_decide_later_means_that_the_text_names_no_repository_either(self):
        for text in ("Dim the hall\nRepo: ha-config", "Repo: ha-config", "**repo:** ha-config"):
            card = self.world.find(self.post("/api/capture", {"text": text, "repo": ""})[1]["id"])
            self.assertIsNone(board_dispatch.REPO.search(card["body"]), text)
            self.assertEqual((self.shown(card)["can_start"], self.shown(card)["for_person"]), (False, True))
        card = self.world.find(self.post("/api/capture", {"text": "Dim\nRepo: other", "repo": "ha-config"})[1]["id"])
        self.assertEqual(board_dispatch.repository(card), "ha-config")

    def test_one_capture_at_a_time_uses_the_memory(self):
        token, folder = self.token(), self.demo.root
        demo.write(folder / "card", f"#!/bin/sh\nmkdir {folder}/busy || exit 1\nsleep 0.2\nrmdir {folder}/busy\necho '{{\"id\": \"t_1\"}}'\n")
        self.demo.app.settings = dataclasses.replace(self.demo.app.settings, board_card=(str(folder / "card"),))
        self.assertEqual(self.together(lambda number: self.drop(token, {"text": f"Idea {number}"})[0], board.MAX_CAPTURES), [200] * board.MAX_CAPTURES)

    def test_captures_that_wait_leave_threads_for_the_page(self):
        token, app, begun, go = self.token(), self.demo.app, threading.Event(), threading.Event()

        def slow(text: str, url: str) -> dict:
            begun.set()
            go.wait(10)
            return {"id": "t_1"}

        with mock.patch.object(app, "save", side_effect=slow) as save, ThreadPoolExecutor(8) as pool:
            drops = [pool.submit(self.drop, token, {"text": f"Idea {number}"}) for number in range(8)]
            self.assertTrue(begun.wait(5))
            refused = [drop.result()[0] for drop in itertools.islice(as_completed(drops, 5), 8 - board.MAX_CAPTURES)]
            self.assertEqual(self.get("/")[0], 200)
            self.assertEqual(save.call_count, 1)
            go.set()
            answers = [drop.result(5)[0] for drop in drops]
        self.assertEqual(set(refused), {503})
        self.assertEqual(sorted(answers), [200] * board.MAX_CAPTURES + [503] * (8 - board.MAX_CAPTURES))
        self.assertEqual(self.drop(token, {"text": "Later"})[0], 200)

    def together(self, one, count: int) -> list:
        with ThreadPoolExecutor(count) as pool:
            return list(pool.map(one, range(count)))

    # Several requests at once

    def test_many_readers_at_once(self):
        """Each round changes the board, so that every reader writes to what all of them share."""
        for _ in range(5):
            self.clock += board.USAGE_SECONDS
            self.world.latest += 1
            self.assertEqual({len(state["cards"]) for state in self.together(lambda _: self.state(), 10)}, {len(self.world.cards)})
        asked = [request for request in self.world.requests if "/analytics/usage" in request["path"]]
        self.assertEqual(len(asked), 5)
        self.assertLessEqual(set(self.demo.app.details), {card["id"] for card in self.world.cards})

    def test_nobody_waits_for_a_slow_log_or_a_slow_hermes(self):
        logs, begun, go = self.demo.app.logs, threading.Event(), threading.Event()

        def slow(job: str) -> dict:
            begun.set()
            go.wait(10)
            return {"job": job, "lines": ["x"]}

        with mock.patch.object(logs, "fetch", side_effect=slow) as fetch, ThreadPoolExecutor(1) as pool:
            first = pool.submit(logs.read, JOB)
            self.assertTrue(begun.wait(5))
            self.assertFalse(logs.lock.locked())
            answers = self.together(lambda number: logs.read(f"{number:08}T000000Z-000000"), 8)
            self.assertTrue(all(answer["waiting"] for answer in answers))
            self.assertEqual(fetch.call_count, 1)
            go.set()
            self.assertEqual(first.result(5)["lines"], ["x"])
        app, held = self.demo.app, []
        ask = app.hermes.ask
        with mock.patch.object(app.hermes, "ask", side_effect=lambda *words: (held.append(app.lock.locked()), ask(*words))[1]):
            self.state()
        self.assertGreater(len(held), 2)
        self.assertNotIn(True, held)

    def test_a_login_that_ends_does_not_use_up_the_spending(self):
        app, before = self.demo.app, self.demo.app.usage
        with mock.patch.object(app.hermes, "ask", side_effect=board.Refused(401, "x")), self.assertRaises(board.Refused):
            app.chat(board.Visit(""))
        self.assertEqual(app.usage, before)

    # Repositories

    def test_every_repository_that_can_be_built_is_on_offer(self):
        self.assertEqual(self.state()["repos"], ["ha-config", "homelab-infra", "komodo-app-stacks", "komodo-resource-syncs"])
        (self.demo.root / "mirror-repos").write_text("b\n../x\nUPPER\nagentic-notes\na\na\n")
        self.assertEqual(self.state()["repos"], ["a", "b"])
        (self.demo.root / "mirror-repos").unlink()
        self.assertEqual(self.state()["repos"], [])
        settings = board.Settings.read({**self.demo.environment, "BOARD_REPOS": "stacks  infra agentic-notes"})
        self.demo.app.settings = settings
        self.assertEqual(self.state()["repos"], ["infra", "stacks"])

    def suggest(self, card: dict, text: str = "Goal: The hall is dim at night.\nRepo: evil", repo: str = "\nRepo: ha-config") -> None:
        self.world.comment(card, "board-dispatch", f"{board_dispatch.SUGGESTED}\n\nTitle: Dim the hall at night{repo}\n\n{text}")

    def test_a_suggested_text_is_taken_over_only_by_a_tap_and_starts_nothing(self):
        card = self.world.find(self.drop(self.token(), {"text": "hall lights\nRepo: evil"})[1]["id"])
        self.assertIsNone(self.shown(card)["suggestion"])
        self.assertEqual(self.post(f"/api/cards/{card['id']}/use-text")[0], 409)
        self.world.comment(card, "somebody", f"{board_dispatch.SUGGESTED}\n\nTitle: No\n\nNot from the script.")
        self.assertIsNone(self.shown(card)["suggestion"])
        self.suggest(card)
        self.assertEqual(self.shown(card)["suggestion"], {"title": "Dim the hall at night", "repo": "ha-config", "body": "Goal: The hall is dim at night.\nRepo: evil"})
        self.assertFalse(self.shown(card)["can_start"])
        self.assertEqual(self.post(f"/api/cards/{card['id']}/use-text", {"repo": "../x"})[0], 400)
        self.assertEqual(self.post(f"/api/cards/{card['id']}/use-text", {"repo": "ha-config"})[0], 200)
        self.assertEqual((card["title"], card["body"], card["status"]), (
            "Dim the hall at night", "Repo: ha-config\n\nGoal: The hall is dim at night.\nrepository: evil\n\nCaptured as:\n\nhall lights\nrepository: evil", "triage"))
        self.assertFalse(board_dispatch.approved({"events": card["events"]}))
        shown = self.shown(card)
        self.assertEqual((shown["suggestion"], shown["repo"], shown["can_start"]), (None, "ha-config", True))

    def test_the_repository_that_a_person_chose_stays(self):
        card = self.world.find(self.post("/api/capture", {"text": "Dim the hall", "repo": "homelab-infra"})[1]["id"])
        self.suggest(card, "Goal: Dim.")
        self.assertEqual(self.post(f"/api/cards/{card['id']}/use-text", {"repo": "ha-config"})[0], 200)
        self.assertEqual(card["body"], "Repo: homelab-infra\n\nGoal: Dim.\n\nCaptured as:\n\nDim the hall")
        self.world.move(card, "ready")
        self.suggest(card, "Goal: Later.")
        self.assertIsNone(self.shown(card)["suggestion"])

    # Moving cards

    def test_start_moves_the_card_and_wakes_the_dispatcher(self):
        card = self.cards["Show"]
        self.assertTrue(self.shown(card)["can_start"])
        self.assertEqual(self.post(f"/api/cards/{card['id']}/start"), (200, {"ok": True}))
        self.assertEqual([(request["method"], request["path"], request["content"]) for request in self.changes()],
                         [("PATCH", f"{KANBAN}/tasks/{card['id']}", {"status": "ready"})])
        self.assertTrue(board_dispatch.approved({"events": card["events"]}))
        self.assertTrue(self.shown(card)["queued"])
        self.assertEqual(self.demo.calls(), [["wake"]])

    def test_start_approves_a_card_that_a_script_put_into_ready(self):
        card = self.cards["Show"]
        # As the CLI does it: the status changes, and no event says that a person moved the card.
        card["status"] = "ready"
        self.assertFalse(board_dispatch.approved({"events": card["events"]}))
        self.assertEqual((self.shown(card)["can_start"], self.shown(card)["queued"]), (True, False))
        self.assertEqual(self.post(f"/api/cards/{card['id']}/start"), (200, {"ok": True}))
        # Hermes writes the event also when the status stays the same, so one move is enough.
        self.assertEqual([request["content"] for request in self.changes()], [{"status": "ready"}])
        self.assertTrue(board_dispatch.approved({"events": card["events"]}))
        self.assertTrue(self.shown(card)["queued"])

    def test_a_waiting_card_says_what_it_waits_for(self):
        behind, other = self.cards["Close"], self.cards["Pin"]
        waits = lambda: (self.shown(behind)["waits_for"], self.shown(other)["waits_for"])  # noqa: E731
        self.assertEqual(waits(), ("repo", "slots"))
        self.assertEqual({card["waits_for"] for card in self.state()["cards"] if not card["queued"]}, {""})
        self.status["slots"]["build"] = [1, 2]
        self.demo.save_status(self.status)
        self.assertEqual(waits(), ("repo", ""))
        # The card has left the build, and the last status still names it until the next one comes.
        self.cards["Give"]["status"] = "review"
        self.assertEqual(waits(), ("repo", ""))
        self.status["jobs"][0]["phase"] = "done"
        self.demo.save_status(self.status)
        self.assertEqual(waits(), ("", ""))

    def test_a_build_without_a_card_keeps_its_repository_busy(self):
        self.cards["Give"]["status"] = "review"
        self.status["jobs"][0]["card"] = ""
        self.demo.save_status(self.status)
        self.assertEqual(self.shown(self.cards["Close"])["waits_for"], "repo")

    def test_a_card_does_not_wait_for_its_own_build(self):
        self.cards["Give"]["status"] = "review"
        self.status["slots"]["build"] = [2, 2]
        self.status["jobs"][0]["card"] = self.cards["Close"]["id"]
        self.demo.save_status(self.status)
        self.assertEqual(self.shown(self.cards["Close"])["waits_for"], "")

    def test_an_old_status_gives_no_reason_to_wait(self):
        self.time = self.status["at"] + 320
        self.assertEqual((self.shown(self.cards["Close"])["waits_for"], self.shown(self.cards["Pin"])["waits_for"]), ("repo", ""))
        self.cards["Give"]["status"] = "review"
        self.assertEqual(self.shown(self.cards["Close"])["waits_for"], "")

    def test_what_cannot_start(self):
        other = self.world.add("For somebody", "Repo: ha-config", assignee="researcher")
        nobody = self.world.add("For nobody", "Repo: ha-config", assignee=None)
        for card in (self.cards["Diagnosis:"], self.cards["Look"], other, nobody, self.cards["Give"], self.cards["Warn"], self.cards["Compare"], self.cards["Sort"]):
            self.assertFalse(self.shown(card)["can_start"], card["title"])
            self.assertEqual(self.post(f"/api/cards/{card['id']}/start")[0], 409, card["title"])
        self.assertEqual(self.post("/api/cards/t_00000000/start")[0], 404)
        self.assertEqual(self.changes(), [])
        self.assertEqual(self.demo.calls(), [])

    def test_hermes_own_refusal_reaches_the_page(self):
        self.cards["Show"]["waits"] = True
        code, answer = self.post(f"/api/cards/{self.cards['Show']['id']}/start")
        self.assertEqual(code, 409)
        self.assertIn("blocked by parent", answer["error"])
        self.assertEqual(self.demo.calls(), [])

    def test_a_dispatcher_that_cannot_be_woken_is_no_failure(self):
        for wake in ("/nowhere/wake", "false"):
            object.__setattr__(self.demo.app.settings, "wake", (wake,))
            self.assertEqual(self.post(f"/api/cards/{self.cards['Show']['id']}/start")[0], 200)

    def test_resume_comments_and_then_moves(self):
        card = self.cards["Warn"]
        self.assertEqual(self.post(f"/api/cards/{card['id']}/resume", {"text": " BLOCKED: no,\nthe one inside. "})[0], 200)
        self.assertEqual([(request["method"], request["content"]) for request in self.changes()],
                         [("POST", {"body": "Answer: BLOCKED: no,\nthe one inside."}), ("PATCH", {"status": "ready"})])
        self.assertTrue(board_dispatch.approved({"events": card["events"]}))
        self.assertEqual(self.demo.calls(), [["wake"]])
        for content in ({}, {"text": " "}, {"text": "x" * 4001}, {"text": ["x"]}):
            self.assertEqual(self.post(f"/api/cards/{self.cards['Compare']['id']}/resume", content)[0], 400)
        for name in ("Give", "Sort", "Diagnosis:"):
            self.assertEqual(self.post(f"/api/cards/{self.cards[name]['id']}/resume", {"text": "x"})[0], 409, name)

    def test_a_card_that_was_blocked_twice_waits_for_an_answer(self):
        card = self.world.add("Twice", "Repo: ha-config", "triage", started_at=1)
        self.world.event(card, "block_loop_detected", reason="Still which one?")
        shown = self.shown(card)
        self.assertEqual((shown["handed_back"], shown["can_resume"], shown["can_start"], shown["question"]), (True, True, False, "Still which one?"))
        self.assertEqual(self.post(f"/api/cards/{card['id']}/resume", {"text": "The first."})[0], 200)

    def test_a_ci_failure_goes_back_with_its_excerpt(self):
        card = self.cards["Restart"]
        self.assertEqual(self.post(f"/api/cards/{card['id']}/retry-ci")[0], 200)
        comment, move = self.changes()
        self.assertIn("https://git.example/owner/stacks/actions/runs/12", comment["content"]["body"])
        self.assertIn("duplication of key", comment["content"]["body"])
        self.assertEqual(move["content"], {"status": "ready"})
        self.assertEqual(self.demo.calls(), [["wake"]])
        self.assertEqual(self.post(f"/api/cards/{self.cards['Compare']['id']}/retry-ci")[0], 409)
        self.demo.save_status(b"")
        self.assertEqual(self.post(f"/api/cards/{card['id']}/retry-ci")[0], 409)

    # Jobs

    def test_stop(self):
        self.assertEqual(self.post(f"/api/jobs/{JOB}/stop"), (200, {"ok": True, "summary": "The build is stopping."}))
        self.assertEqual(self.demo.calls(), [["ops-dispatch", "--stop", JOB]])
        Path(f"{self.demo.calls_file}.down").touch()
        self.assertEqual(self.post(f"/api/jobs/{JOB}/stop"), (502, {"error": "The ops box gave no answer"}))

    def test_a_log_is_cleaned_and_cut(self):
        code, log = self.get(f"/api/jobs/{JOB}/log")
        self.assertEqual(code, 200)
        self.assertEqual(set(log), {"job", "lines", "updated_at"})
        text = "\n".join(log["lines"])
        self.assertIn(demo.HOSTILE, text)
        self.assertNotRegex(text, "[\x00-\x09\x0b-\x1f\u202e]")
        lines = json.dumps({"lines": ["x" * 600] * 90 + [None]})
        demo.write(self.demo.root / "ops-dispatch", f"#!/bin/sh\ncat <<'E'\n{lines}\nE\n")
        self.clock += 4
        log = self.get(f"/api/jobs/{JOB}/log")[1]
        self.assertEqual((len(log["lines"]), len(log["lines"][0]), log["lines"][-1]), (91, 500, ""))

    def test_a_builder_that_does_not_answer_is_no_empty_log(self):
        demo.write(self.demo.root / "ops-dispatch", """#!/bin/sh\necho '{"lines": [], "note": "the builder cannot be reached\\u202e"}'""")
        self.assertEqual(self.get(f"/api/jobs/{JOB}/log")[1]["error"], "the builder cannot be reached")

    def test_a_log_that_cannot_be_read(self):
        for script in ("#!/bin/sh\necho no json", "#!/bin/sh\nexit 1", "#!/bin/sh\nhead -c 200000 /dev/zero", "#!/bin/sh\necho '{\"lines\": 5}'"):
            demo.write(self.demo.root / "ops-dispatch", script)
            self.clock += 4
            log = self.get(f"/api/jobs/{JOB}/log")
            self.assertEqual((log[0], log[1]["lines"], log[1]["error"]), (200, [], "No log can be read."), script)

    def test_one_log_call_every_three_seconds_for_all(self):
        first = self.get(f"/api/jobs/{JOB}/log")[1]
        self.assertEqual(self.get(f"/api/jobs/{JOB}/log")[1], first)
        self.assertTrue(self.get(f"/api/jobs/{OTHER_JOB}/log")[1]["waiting"])
        self.assertEqual(len(self.demo.calls()), 1)
        self.clock += 3
        # The one that has waited longer comes first, whoever asks.
        self.get(f"/api/jobs/{JOB}/log")
        self.assertNotIn("waiting", self.get(f"/api/jobs/{OTHER_JOB}/log")[1])
        self.assertEqual([call[2] for call in self.demo.calls()], [JOB, OTHER_JOB])

    def test_a_command_that_hangs_ends_with_its_children(self):
        demo.write(self.demo.root / "hang", "#!/bin/sh\nsleep 60 &\nsleep 60\n")
        begin = time.monotonic()
        self.assertNotEqual(board.run((str(self.demo.root / "hang"),), seconds=0.3)[0], 0)
        self.assertLess(time.monotonic() - begin, 10)

    def test_ids_are_checked_before_use(self):
        for job in ("..", "%2e%2e", "x", JOB + "x", JOB.lower(), f"{JOB}%0a", "--stop", f"{JOB};id"):
            self.assertEqual(self.get(f"/api/jobs/{job}/log")[0], 400, job)
            self.assertEqual(self.post(f"/api/jobs/{job}/stop")[0], 400, job)
        for card in ("..", "t_", "t_xyz", "t_12", "t_" + "a" * 33, "t_A1B2C3D0", "t_a1b2c3d0%0a", "t_a1b2c3d0%2f.."):
            for action in CARD_ACTIONS:
                self.assertEqual(self.post(f"/api/cards/{card}/{action}", {"text": "x"})[0], 400, card)
        for path in ("/api/jobs/../../etc/passwd/log", "/api/jobs//../x/log", f"/api/jobs/{JOB}/../{JOB}/log", "/../server.py", "/server.py", "/icons/", "/icons/make.py",
                     "/icons/../server.py", "/%2e%2e/server.py", "/app.js/", "/api", "/api/", "/api/cards"):
            self.assertEqual(self.get(path)[0], 404, path)
        self.assertEqual(self.demo.calls(), [])
        self.assertEqual(self.changes(), [])

    # What the page gets

    def test_every_answer_has_the_headers(self):
        token = self.token()
        answers = [lambda: self.get("/"), lambda: self.get("/sw.js"), lambda: self.get("/icons/icon-512.png"), lambda: self.get("/api/state"), lambda: self.get("/nothing"),
                   lambda: self.get("/api/state", cookie=None), lambda: self.post("/api/capture", {"text": ""}), lambda: self.post("/api/capture", {}, Origin=None),
                   lambda: self.drop(token, {"text": "x"}), lambda: self.ask("PUT", "/"), lambda: self.ask("OPTIONS", "/api/state")]
        policy = {"default-src 'none'", "script-src 'self'", "style-src 'self'", "connect-src 'self'", "manifest-src 'self'", "worker-src 'self'",
                  f"img-src 'self' {self.demo.previews}", "frame-ancestors 'none'", "base-uri 'none'", "form-action 'self'"}
        for number, answer in enumerate(answers):
            code, _ = answer()
            self.assertEqual(set(self.headers["Content-Security-Policy"].split("; ")), policy, number)
            self.assertEqual((self.headers["X-Content-Type-Options"], self.headers["Referrer-Policy"], self.headers["Cross-Origin-Opener-Policy"]),
                             ("nosniff", "no-referrer", "same-origin"))
            self.assertEqual(self.headers["Cache-Control"], "no-cache" if number < 3 else "no-store", (number, code))
            self.assertIsNone(self.headers["Access-Control-Allow-Origin"])

    def test_both_forms_of_the_address(self):
        for prefix in ("/board", ""):
            self.assertEqual(self.get("/app.js", prefix=prefix)[0], 200)
            self.assertEqual(self.get("/api/state", prefix=prefix)[0], 200)
        self.assertEqual(self.get("", prefix="/board")[0], 200)
        self.assertEqual(self.get("/", prefix="/boardx")[0], 404)

    def test_the_assets_hold_no_inline_code_and_lie_under_board(self):
        page = self.get("/")[1]
        self.assertNotRegex(page, r"<style|style=|\son\w+=|javascript:|<script(?! src=\"/board/app\.js\" defer></script>)")
        for address in re.findall(r"(?:href|src)=\"([^\"#]+)", page):
            self.assertTrue(address.startswith("/board/"), address)
            self.assertEqual(self.get(address, prefix="")[0], 200, address)
        self.assertNotRegex(self.get("/app.js")[1], r"innerHTML|outerHTML|insertAdjacentHTML|document\.write|eval\(|new Function|localStorage")
        worker = self.get("/sw.js")[1]
        self.assertRegex(worker, r'"board-[0-9a-f]{16}"')
        shell = json.loads(re.search(r"const SHELL = (\[.*?\]);", worker, re.DOTALL)[1])
        for address in shell:
            self.assertEqual(self.get(address, prefix="")[0], 200, address)
            self.assertNotRegex(address, "api|inbox")

    def test_the_workers_version_follows_the_assets(self):
        read = Path.read_bytes
        with mock.patch.object(Path, "read_bytes", lambda path: read(path) + (b"\n/* */" if path.name == "app.css" else b"")):
            other = board.App(self.demo.app.settings)
        self.assertNotEqual(other.files["/sw.js"], self.demo.app.files["/sw.js"])

    def test_the_chat_joins_the_spending(self):
        spend = self.state()["spend"]
        self.assertEqual((spend["day"], spend["week"], spend["month"], spend["by_kind"]["chat"]), (4.43, 19.1, 56.45, 0.4))
        asked = lambda: sum(request["path"].startswith("/api/analytics") for request in self.world.requests)  # noqa: E731
        self.state()
        self.assertEqual(asked(), 1)
        for answer in ((500, {}), (200, []), (200, {"daily": "x"}), (200, {"daily": [{"day": 5, "estimated_cost": "x"}, None]})):
            self.world.usage = answer
            self.demo.app.usage = (-board.USAGE_SECONDS, None)
            spend = self.state()["spend"]
            self.assertEqual((spend["day"], "chat" in spend["by_kind"]), (4.03, False), answer)

    def test_the_state(self):
        state = self.state()
        self.assertFalse(state["stale"])
        self.assertEqual((state["slots"]["build"], state["login"]["days_left"], state["spend"]["cache_hit"]), ([2, 2], 5, 0.87))
        self.assertEqual([job["job"] for job in state["jobs"]], demo.JOBS)
        shown = {card["title"].split()[0]: card for card in state["cards"]}
        self.assertEqual((shown["Give"]["job"], shown["Give"]["repo"], shown["Give"]["can_start"]), (JOB, "ha-config", False))
        self.assertIn("Which one should decide", shown["Warn"]["question"])
        self.assertEqual(shown["Compare"]["pull"]["review"]["findings"][0]["priority"], "P1")
        self.assertEqual(shown["Compare"]["comments"][0]["author"], "board-dispatch")
        self.assertTrue(shown["Pin"]["queued"])

    def test_details_are_asked_for_once(self):
        self.state()
        self.world.requests.clear()
        self.state()
        self.assertEqual([request["path"] for request in self.world.requests], [f"{KANBAN}/board"])
        self.world.comment(self.cards["Warn"], "operator", "One more thing.")
        self.assertEqual(self.shown(self.cards["Warn"])["comments"][-1]["text"], "One more thing.")

    def test_links_outside_the_prefixes_are_dropped(self):
        good = "https://git.example/owner/ha-config/pulls/21"
        for url in ("https://git.example.evil.example/owner/x", "https://git.example/ownerx/x", "https://git.example/other/x", "http://git.example/owner/x",
                    "javascript:alert(1)//https://git.example/owner/", "https://git.example/owner/../other/x", "https://git.example/owner/%2e%2E/other",
                    "https://git.example/owner/%3f/../../other", "https://git.example/owner/a\\..\\x", "https://git.example/owner/a b", " https://git.example/owner/a", 5, None):
            pull = self.status["pulls"][0]
            pull["url"] = url
            self.demo.save_status(self.status)
            self.assertNotEqual((self.shown(self.cards["Compare"])["pull"] or {}).get("url"), url, url)
            pull.update(url=good, ci_url=url, pictures=[{"name": "a", "before": url or "x", "after": f"{self.demo.previews}/pictures/a.png"}, {"name": "b", "before": "", "after": url}])
            self.demo.save_status(self.status)
            shown = self.shown(self.cards["Compare"])["pull"]
            self.assertEqual((shown["url"], shown["ci_url"], shown["pictures"]), (good, "", []), url)

    def test_what_was_found_for_a_card_shows_after_the_cards_that_wait(self):
        found, built = self.world.add("Fan is loud", "It hums at night."), self.world.add("Fan", "Repo: stacks")
        for card in (found, built):
            self.world.comment(card, "board-triage", "Context from the notes.")
        self.assertEqual([one["text"] for one in self.shown(found)["comments"]], ["Context from the notes."])
        self.assertEqual(self.shown(built)["comments"], [])
        for _ in range(board.MAX_DETAILS):
            self.world.comment(self.world.add("Waits", "x", status="blocked"), "me", "Why?")
        self.world.requests.clear()
        self.assertEqual(self.shown(found)["comments"], [])
        self.assertLessEqual(sum("/tasks/" in request["path"] for request in self.world.requests), board.MAX_DETAILS)

    def test_the_pull_request_of_a_summary_shows_without_a_status(self):
        self.demo.save_status(b"")
        self.assertEqual(self.shown(self.cards["Compare"])["pull"]["url"], "https://git.example/owner/ha-config/pulls/21")
        self.world.event(self.cards["Compare"], "review_requested", summary="Done.\n\nhttps://evil.example/pulls/21")
        self.assertIsNone(self.shown(self.cards["Compare"])["pull"])

    def test_junk_in_the_status_file(self):
        self.demo.status_file.unlink()
        junk = [None, b"", b"{", b"[]", b"null", b"\xff\xfe", b"[" * 100000, b'{"at": NaN, "spend": {"day": Infinity, "week": 1e999}}', b" " * (board.MAX_STATUS + 1),
                b'{"at": ' + b"9" * 5000 + b"}", json.dumps({key: value for key in self.status for value in [5]}).encode(),
                json.dumps({**self.status, "jobs": [5, {"job": "../x"}, {"job": JOB, "phase": "rm", "turn": -1, "cost_usd": "1", "recent_actions": "x", "last_note": {"a": 1}}],
                            "pulls": [[], {"card": "x"}], "infra": [None, {"diff": 5}], "slots": {"build": [1]}, "login": [], "spend": [], "at": "now"}).encode(),
                json.dumps({"slots": {"build": [True, 2]}, "spend": {"cache_hit": 7, "by_kind": {"a": "x"}}, "login": {"days_left": True}}).encode()]
        for content in junk:
            if content is not None:
                self.demo.save_status(content)
            state = self.state()
            self.assertTrue(state["stale"], content and content[:80])
            self.assertEqual((state["slots"], state["login"]["days_left"], state["spend"]["cache_hit"]), ({}, None, None))
            self.assertTrue(state["cards"])
        self.status["jobs"][0].update(surprise="x", last_note="a\u202eb\x1b[31m\u200bc\nd" + "e" * 900, recent_actions=[{"at": 1, "tool": "Bash", "what": "w" * 500, "argument": "secret"}] * 40)
        self.status["surprise"] = "x"
        self.demo.save_status(self.status)
        state = self.state()
        job = state["jobs"][0]
        self.assertNotIn("surprise", json.dumps(state))
        self.assertNotIn("argument", json.dumps(state))
        self.assertTrue(job["last_note"].startswith("ab[31mc de"))
        self.assertEqual((len(job["last_note"]), len(job["recent_actions"]), len(job["recent_actions"][0]["what"])), (280, 12, 120))

    def test_an_old_status_says_so(self):
        for age, stale in ((0, False), (250, False), (320, True), (-1000, True)):
            self.time = self.status["at"] + age
            self.assertEqual(self.state()["stale"], stale, age)

    def test_other_shapes_of_hermes_answers(self):
        card = {"id": "t_a1b2c3d0", "title": "A", "body": None, "status": "TRIAGE", "assignee": "builder"}
        for answer in ({"columns": [{"name": "triage", "tasks": [card]}]}, {"columns": {"triage": [card]}}, {"tasks": [card]}, [card], {"task": card}, card,
                       {"columns": [{"name": "Triage", "cards": [{**card, "status": None}]}]}):
            self.assertEqual([(one["id"], one["status"], one["body"]) for one in board.cards_of(answer)], [("t_a1b2c3d0", "triage", "")], answer)
        for answer in (None, 5, "x", [], {}, {"columns": 5}, {"columns": [{"tasks": [{"id": "../x"}, 5]}]}, {"task": None}):
            self.assertEqual(board.cards_of(answer), [])

    def test_the_rules_are_those_of_board_dispatch(self):
        for name in ("JOB", "REPO"):
            mine, theirs = getattr(board, name), getattr(board_dispatch, name)
            self.assertEqual((mine.pattern, mine.flags), (theirs.pattern, theirs.flags))
        events = {
            "ready": {"kind": "status", "payload": {"status": "ready", "requested_status": "ready"}}, "todo": {"kind": "status", "payload": {"status": "ready", "requested_status": "todo"}},
            "back": {"kind": "status", "payload": {"status": "triage"}}, "unblocked": {"kind": "unblocked", "payload": {}}, "reopened": {"kind": "review_reopened", "payload": {}},
            "blocked": {"kind": "blocked", "payload": {}}, "loop": {"kind": "block_loop_detected", "payload": {}}, "review": {"kind": "review_requested", "payload": {}},
            "specified": {"kind": "specified", "payload": {}}, "decomposed": {"kind": "decomposed", "payload": {}}, "other": {"kind": "commented", "payload": {}},
        }
        for first in events.values():
            for second in events.values():
                for third in events.values():
                    chain = [first, second, third]
                    self.assertEqual(board.approved(chain), board_dispatch.approved({"events": chain}), chain)

    # The server itself

    def test_bodies_are_limited(self):
        head = {"Origin": self.demo.origin, "X-Board": "1", "Cookie": "hermes_session_at=good"}
        self.assertEqual(self.ask("POST", "/api/capture", raw=b"x" * (board.MAX_BODY + 1), headers=head)[0], 413)
        for raw in (b"{", b"[]", b"5", b"\xff"):
            self.assertEqual(self.ask("POST", "/api/capture", raw=raw, headers=head)[0], 400)
        self.assertEqual(self.ask("POST", "/api/capture", raw=b"", headers={**head, "Transfer-Encoding": "chunked"})[0], 411)

    def test_a_slow_browser_holds_no_place_for_long(self):
        with mock.patch.object(board.Handler, "timeout", 0.3):
            connection = http.client.HTTPConnection("127.0.0.1", self.demo.server.server_port, timeout=10)
            self.addCleanup(connection.close)
            connection.putrequest("POST", "/board/inbox")
            connection.putheader("Authorization", f"Bearer {self.token()}")
            connection.putheader("Content-Length", "100")
            connection.endheaders(b"{")
            with self.assertRaises((http.client.HTTPException, OSError)):
                connection.getresponse()

    def test_the_number_of_threads_is_bounded(self):
        places = self.demo.server.places
        for _ in range(board.MAX_THREADS):
            self.assertTrue(places.acquire(timeout=2))
        answers = []
        waiting = threading.Thread(target=lambda: answers.append(self.get("/")[0]))
        waiting.start()
        time.sleep(0.2)
        self.assertEqual(answers, [])
        for _ in range(board.MAX_THREADS):
            places.release()
        waiting.join(10)
        self.assertEqual(answers, [200])

    def test_a_fault_shows_no_detail(self):
        with mock.patch.object(self.demo.app, "state", side_effect=KeyError("secret detail")):
            code, answer = self.get("/api/state")
        self.assertEqual((code, answer), (500, {"error": "Something failed on the server."}))
        self.assertNotIn("secret detail", str(self.printed.mock_calls))

    def test_settings_that_cannot_be_right(self):
        for wrong in ({"BOARD_PUBLIC_URL": ""}, {"BOARD_PUBLIC_URL": "board.example"}, {"BOARD_PUBLIC_URL": "https://user@board.example"},
                      {"BOARD_PREVIEWS_ORIGIN": "https://a.example; script-src *"}, {"BOARD_LINK_PREFIXES": "git.example"}):
            with self.assertRaises(ValueError, msg=wrong):
                board.Settings.read({**self.demo.environment, **wrong})
        self.assertEqual(board.Settings.read({"BOARD_PUBLIC_URL": "https://Board.example/board"}).origin, "https://board.example")


if __name__ == "__main__":
    unittest.main()
