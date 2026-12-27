"""Hermetic tests: cards on a fake board and a fake agent-dispatch, both kept in one JSON file."""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts/agent"))
import board_dispatch as bd  # noqa: E402

JOBS = ["20260102T030405Z-000001", "20260102T030405Z-000002"]
PULL = "https://github.com/owner/stacks/pull/1"
FAKE = r"""#!/usr/bin/env python3
import json, os, sys
path = os.environ["FAKE_WORLD"]
world = json.load(open(path))
words = sys.argv[1:]
def option(name):
    return words[words.index(name) + 1] if name in words else None
def card(name):
    return next(card for card in world["cards"] if card["task"]["id"] == name)
def event(target, kind, **payload):
    world["clock"] += 1
    target["events"].append({"kind": kind, "payload": payload or None, "created_at": world["clock"]})
code = 0
if words[0] == "kanban":
    verb, name = words[1], words[2] if len(words) > 2 else ""
    if verb == "list":
        print(json.dumps([c["task"] for c in world["cards"]
                          if c["task"]["status"] == option("--status") and c["task"]["assignee"] == option("--assignee")]))
    elif verb == "show":
        print(json.dumps(card(name)))
    elif verb in world["broken"]:
        code = 1
    elif verb == "heartbeat":
        card(name)["beats"] = card(name).get("beats", []) + [option("--note")]
    elif verb == "comment":
        world["clock"] += 1
        card(name)["comments"].append({"author": option("--author"), "body": words[3], "created_at": world["clock"]})
    else:
        target = card(name)
        # Like Hermes, which sends a card that is blocked again to triage.
        again = verb == "block" and any(past["kind"] == "blocked" for past in target["events"])
        target["task"]["status"] = {"claim": "running", "block": "triage" if again else "blocked",
                                    "request-review": "review", "reclaim": "ready", "complete": "done", "archive": "archived"}[verb]
        event(target, {"claim": "claimed", "block": "block_loop_detected" if again else "blocked",
                       "request-review": "review_requested", "reclaim": "reclaimed", "complete": "completed", "archive": "archived"}[verb])
        target["said"] = option("--summary") or " ".join(words[3:])
else:
    world["calls"].append({"words": words, "prompt": "" if words[0].startswith("--") else sys.stdin.read()})
    if words[0] == "--status":
        print(json.dumps(world["progress"]))
    elif words[0] == "--job":
        print(json.dumps(world["results"].get(words[1], {"status": "running", "summary": "still running"})))
    elif words[0] == "--stop":
        print(json.dumps({"status": "ok", "summary": "stopped"}))
    else:
        print(json.dumps(world["start"].pop(0) if words[0] != "board" else world["outline"]))
json.dump(world, open(path, "w"))
sys.exit(code)
"""


def started(job: str) -> dict:
    return {"status": "running", "summary": "started", "job_id": job}


class BoardTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        (self.root / "fake").write_text(FAKE)
        (self.root / "fake").chmod(0o755)
        self.world = self.root / "world.json"
        self.save({"clock": 0, "cards": [], "calls": [], "results": {}, "broken": [],
                   "progress": {"phase": "build", "turn": 4, "max_turns": 300, "elapsed_s": 130, "cost_usd": 1.234},
                   "start": [started(job) for job in JOBS]})
        env = {"FAKE_WORLD": str(self.world), "BOARD_DISPATCH_HERMES": str(self.root / "fake"),
               "BOARD_DISPATCH_COMMAND": str(self.root / "fake"), "BOARD_DISPATCH_STATE": str(self.root / "state"),
               "BOARD_STATUS_FILE": str(self.root / "status.json")}
        patch = mock.patch.dict(os.environ, env)
        patch.start()
        self.addCleanup(patch.stop)

    def load(self) -> dict:
        return json.loads(self.world.read_text())

    def save(self, world: dict) -> None:
        self.world.write_text(json.dumps(world))

    @contextlib.contextmanager
    def change(self):
        world = self.load()
        yield world
        self.save(world)

    def add(self, name="t_1", status="ready", by_person=True, body="Goal: greet\nRepo: homelab-infra", assignee="builder"):
        with self.change() as world:
            events = [{"kind": "created", "payload": {"status": status}, "created_at": 0}]
            if by_person:
                events.append({"kind": "status", "payload": {"status": "ready"}, "created_at": 0})
            world["cards"].append({"task": {"id": name, "title": "Greet", "body": body, "assignee": assignee, "status": status},
                                   "events": events, "comments": []})

    def run_pass(self) -> int:
        self.errors = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(self.errors):
            return bd.main()

    def card(self, name="t_1") -> dict:
        return next(card for card in self.load()["cards"] if card["task"]["id"] == name)

    def status(self, name="t_1") -> str:
        return self.card(name)["task"]["status"]

    def move(self, name="t_1", kind="status", say=None):
        """What a person does on the board's page: write a remark, then move the card to Ready."""
        with self.change() as world:
            card = next(card for card in world["cards"] if card["task"]["id"] == name)
            world["clock"] += 1
            if say:
                card["comments"].append({"author": "me", "body": say, "created_at": world["clock"]})
            card["task"]["status"] = "ready"
            card["events"].append({"kind": kind, "payload": {"status": "ready"}, "created_at": world["clock"]})

    def starts(self) -> list[dict]:
        return [call for call in self.load()["calls"] if not call["words"][0].startswith("--")]

    def finish(self, job=JOBS[0], **fields):
        with self.change() as world:
            world["results"][job] = {"status": "ok", "summary": "It greets.",
                                     "artifacts": [{"kind": "pull_request", "ref": PULL}]} | fields

    def test_a_card_becomes_a_pull_request(self):
        self.add()
        self.assertEqual((0, "running"), (self.run_pass(), self.status()))
        call = self.load()["calls"][0]
        self.assertEqual(["homelab-infra", "change", "--card", "t_1"], call["words"])
        self.assertEqual("Greet\n\nGoal: greet\nRepo: homelab-infra\n", call["prompt"])
        self.assertEqual((0, "running"), (self.run_pass(), self.status()))
        self.finish()
        self.assertEqual((0, "review"), (self.run_pass(), self.status()))
        self.assertIn(PULL, self.card()["said"])
        self.assertIn(PULL, self.card()["comments"][-1]["body"])
        self.assertIn(JOBS[0], self.card()["comments"][0]["body"])

    def test_one_build_at_a_time(self):
        self.add("t_1")
        self.add("t_2")
        self.run_pass()
        self.run_pass()
        self.assertEqual(("running", "ready"), (self.status("t_1"), self.status("t_2")))
        self.finish()
        self.run_pass()
        self.assertEqual(("review", "running"), (self.status("t_1"), self.status("t_2")))

    def test_two_builds_at_once_but_one_for_each_repository(self):
        self.add("t_1")
        self.add("t_2")
        self.add("t_3", body="Repo: ha-config")
        self.add("t_4", body="Repo: komodo-app-stacks")
        with mock.patch.dict(os.environ, {"BOARD_DISPATCH_BUILDS": "2"}):
            self.run_pass()
            self.assertEqual(["running", "ready", "running", "ready"], [self.status(f"t_{number}") for number in range(1, 5)])
            self.run_pass()
            self.assertEqual(2, len(self.starts()))
            self.finish()
            with self.change() as world:
                world["start"] = [started("20260102T030405Z-000003")]
            self.run_pass()
        self.assertEqual(["review", "running", "running", "ready"], [self.status(f"t_{number}") for number in range(1, 5)])

    def test_a_moved_card_whose_build_still_runs_keeps_its_slot(self):
        self.add("t_1")
        self.run_pass()
        self.move("t_1")
        self.add("t_0", body="Repo: ha-config")
        self.run_pass()
        self.assertEqual(("running", "ready", 1), (self.status("t_1"), self.status("t_0"), len(self.starts())))

    def test_a_running_build_shows_a_sign_of_life_once_a_minute(self):
        self.add()
        self.run_pass()
        now = 1_800_000_000
        for clock in (now, now + 15, now + 59, now + 60):
            with mock.patch("board_dispatch.time.time", return_value=clock):
                self.assertEqual(0, self.run_pass())
        self.assertEqual(["build, turn 4 of 300, 2 min, 1.23 USD"] * 2, self.card()["beats"])
        with self.change() as world:
            world["progress"], world["broken"] = {"phase": None}, ["heartbeat"]
        self.assertEqual((0, "running"), (self.run_pass(), self.status()))

    def test_the_risk_of_the_review_is_on_the_card(self):
        self.add()
        self.run_pass()
        self.finish(review={"risk": "medium", "summary": "x", "findings": [{}, {}]})
        self.run_pass()
        self.assertIn("Review: risk medium, 2 finding(s).", self.card()["said"])

    def test_a_card_is_done_once_its_change_is_merged_and_deployed(self):
        self.add()
        self.run_pass()
        self.finish()
        self.run_pass()
        for state, deploy, status in (("open", "none", "review"), ("merged", "by hand", "review"), ("merged", None, "review"), ("merged", "done", "done")):
            pull = {"jobs": [JOBS[0]], "state": state, "deploy": deploy, "deploy_note": "Runs on\nhome."}
            (self.root / "status.json").write_text(json.dumps({"pulls": [{"jobs": [JOBS[1]], "state": "merged", "deploy": "done"}, pull]}))
            self.assertEqual((0, status), (self.run_pass(), self.status()), pull)
        self.assertEqual("Merged and deployed. Runs on home.", self.card()["said"])
        self.assertEqual([], list((self.root / "state").iterdir()))

    def test_a_pull_request_closed_without_a_merge_leaves_the_card_to_a_person(self):
        self.add()
        self.run_pass()
        self.finish()
        self.run_pass()
        (self.root / "status.json").write_text(json.dumps({"pulls": [{"jobs": [JOBS[0]], "state": "closed", "deploy": "none"}]}))
        for _ in range(2):
            self.assertEqual((0, "review"), (self.run_pass(), self.status()))
        self.assertEqual(1, sum("closed without a merge" in comment["body"] for comment in self.card()["comments"]))
        self.move()
        self.run_pass()
        self.assertNotIn("--resume", self.starts()[-1]["words"])

    def test_an_unreadable_status_changes_nothing(self):
        self.add(status="review")
        for text in ("", "[]", '{"pulls": 3}', '{"pulls": [{"jobs": 7}]}', '{"pulls": [null]}'):
            (self.root / "status.json").write_text(text)
            self.assertEqual((0, "review"), (self.run_pass(), self.status()), text)

    def test_passes_follow_each_other_only_while_something_builds(self):
        outcomes = [(0, True), (0, True), (0, False), (0, True)]
        with mock.patch("board_dispatch.time.sleep") as sleep:
            self.assertEqual(0, bd.watch(lambda: outcomes.pop(0), 600))
            self.assertEqual((1, 2), (len(outcomes), sleep.call_count))
            self.assertEqual(1, bd.watch(lambda: (1, True), 600))
            self.assertEqual(0, bd.watch(lambda: (0, True), 0))
            self.assertEqual(2, sleep.call_count)

    def outline(self, **fields):
        with self.change() as world:
            world["outline"] = {"status": "ok", "summary": "A text for the card.", "job_id": JOBS[1],
                                "outline": {"title": "Dim the hall", "repo": "ha-config", "body": "Goal: The hall is dim."}} | fields

    def test_a_captured_card_gets_one_proposed_text_that_no_build_reads(self):
        captured = f"{bd.CAPTURED}\n\nhall lights"
        self.add("t_1", "triage", False, captured)
        self.add("t_2", "triage", False, "Goal: not captured\nRepo: homelab-infra")
        self.outline()
        self.run_pass()
        self.assertEqual(self.starts(), [])
        with mock.patch.dict(os.environ, {"BOARD_DISPATCH_OUTLINES": "1"}):
            self.assertEqual([self.run_pass() for _ in range(3)], [0, 0, 0])
        self.assertEqual([(call["words"], call["prompt"]) for call in self.starts()], [(["board", "outline"], f"Greet\n\n{captured}")])
        comment, = self.card()["comments"]
        self.assertEqual((comment["author"], comment["body"]),
                         (bd.AUTHOR, f"{bd.SUGGESTED}\n\nTitle: Dim the hall\nRepo: ha-config\n\nGoal: The hall is dim."))
        self.assertEqual((self.status("t_1"), self.status("t_2"), self.card("t_2")["comments"]), ("triage", "triage", []))
        self.assertNotIn("The hall is dim", bd.request(self.card(), False))

    def test_a_proposed_text_that_fails_is_not_tried_again_and_a_full_day_waits(self):
        self.add("t_1", "triage", False, bd.CAPTURED)
        with mock.patch.dict(os.environ, {"BOARD_DISPATCH_OUTLINES": "1"}):
            self.outline(status="blocked", summary="the daily cap", stop_reason="daily_cap", outline=None)
            self.assertEqual([self.run_pass(), self.run_pass()], [0, 0])
            self.assertEqual(len(self.starts()), 1)
            (self.root / f"state/{bd.OUTLINES}.json").unlink()
            self.outline(status="failed", summary="no", outline=None)
            self.assertEqual([self.run_pass(), self.run_pass()], [0, 0])
        self.assertEqual(len(self.starts()), 2)
        self.assertEqual(self.card()["comments"], [])

    def test_only_a_person_starts_a_build(self):
        self.add("t_1", by_person=False)
        self.add("t_2")
        self.run_pass()
        self.run_pass()
        self.assertEqual(("ready", "running"), (self.status("t_1"), self.status("t_2")))
        self.assertEqual([bd.NOT_APPROVED], [comment["body"] for comment in self.card("t_1")["comments"]])

    def record(self, *events, status="ready", name="t_1"):
        """Append events as Hermes writes them, and put the card where they leave it."""
        with self.change() as world:
            card = next(card for card in world["cards"] if card["task"]["id"] == name)
            for kind, payload in events:
                world["clock"] += 1
                card["events"].append({"kind": kind, "payload": payload, "created_at": world["clock"]})
            card["task"]["status"] = status

    def test_a_move_to_to_do_starts_a_build_once_hermes_makes_the_card_ready(self):
        self.add(status="triage", by_person=False)
        self.record(("status", {"status": "todo", "requested_status": "todo"}), status="todo")
        self.run_pass()
        self.assertEqual([], self.starts())
        self.record(("promoted", None))
        self.run_pass()
        self.assertEqual(("running", 1), (self.status(), len(self.starts())))

    def test_a_build_from_to_do_that_failed_needs_a_new_approval(self):
        self.add(status="triage", by_person=False)
        self.record(("status", {"status": "todo", "requested_status": "todo"}), ("promoted", None))
        self.run_pass()
        self.finish(status="failed", summary="Broken.", stop_reason="error", artifacts=[])
        self.run_pass()
        self.record(("promoted", None))
        self.run_pass()
        self.assertEqual(("ready", 1), (self.status(), len(self.starts())))

    def test_a_card_that_hermes_itself_puts_in_to_do_does_not_start(self):
        moved = {"status": "todo", "reason": "ancestor_reopened", "parent": "t_0", "previous_status": "done", "resume_status": "ready"}
        self.add("t_1", by_person=False)
        self.add("t_2")
        for name in ("t_1", "t_2"):
            self.record(("descendant_invalidated", {"ancestor": "t_0"}), ("status", moved), ("promoted", None), name=name)
        self.run_pass()
        self.assertEqual([], self.starts())

    def test_a_card_that_went_back_to_triage_waits(self):
        self.add(status="triage", by_person=False)
        self.record(("status", {"status": "todo", "requested_status": "todo"}), ("status", {"status": "triage", "requested_status": "triage"}),
                    ("specified", None), ("promoted", None))
        self.run_pass()
        self.assertEqual([], self.starts())

    def test_other_cards_are_left_alone(self):
        self.add("t_1", status="triage")
        self.add("t_2", assignee="somebody")
        self.assertEqual((0, []), (self.run_pass(), self.load()["calls"]))

    def test_a_card_without_a_repository_is_blocked(self):
        self.add("t_1", body="Goal: greet")
        self.add("t_2", body="**Repo:** `ha-config`")
        self.run_pass()
        self.assertEqual(("blocked", "running"), (self.status("t_1"), self.status("t_2")))
        self.assertEqual("ha-config", self.load()["calls"][0]["words"][0])

    def test_a_card_from_review_continues_its_pull_request(self):
        self.add()
        self.run_pass()
        self.finish()
        self.run_pass()
        with self.change() as world:
            world["cards"][0]["comments"].append({"author": "default", "body": "BLOCKED: no money", "created_at": 90})
            world["cards"][0]["comments"] += [{"author": author, "body": "Wipe it.", "created_at": 91} for author in ("board-dispatch", "board-triage")]
        self.move(kind="review_reopened", say="Louder.")
        self.run_pass()
        call = self.starts()[-1]
        self.assertEqual(["homelab-infra", "change", "--resume", JOBS[0], "--card", "t_1"], call["words"])
        self.assertIn("came back from review", call["prompt"])
        self.assertTrue(call["prompt"].endswith("Remarks on the card:\n\nLouder.\n"))
        # The pull request was closed meanwhile, so the next try starts anew.
        self.finish(JOBS[1], status="blocked", summary="It is no longer open.", stop_reason="usage", artifacts=[])
        self.run_pass()
        self.assertEqual("blocked", self.status())
        with self.change() as world:
            world["start"].append(started(JOBS[0]))
        self.move(kind="unblocked")
        self.run_pass()
        self.assertEqual(["homelab-infra", "change", "--card", "t_1"], self.starts()[-1]["words"])

    def test_the_answer_to_a_question_reaches_the_builder(self):
        self.add()
        self.run_pass()
        self.finish(status="blocked", summary="Which port?", stop_reason=None, artifacts=[])
        self.run_pass()
        self.move(kind="unblocked", say="Port 9000.")
        self.run_pass()
        self.assertIn("Port 9000.", self.starts()[-1]["prompt"])

    def test_a_failed_build_needs_a_new_approval(self):
        self.add()
        for job, landing, comes_back in ((JOBS[0], "blocked", "unblocked"), (JOBS[1], "triage", "status")):
            self.run_pass()
            self.finish(job, status="failed", summary="Broken.", stop_reason="error", artifacts=[])
            self.run_pass()
            self.assertEqual(landing, self.status())
            with self.change() as world:
                world["cards"][0]["task"]["status"] = "ready"
            self.run_pass()
            self.assertEqual("ready", self.status(), "nobody approved it")
            self.move(kind=comes_back)
        self.assertEqual(2, len(self.starts()))

    def test_a_card_moved_during_its_build_does_not_build_twice(self):
        self.add()
        self.run_pass()
        self.move()
        self.run_pass()
        self.assertEqual("running", self.status())
        self.finish()
        self.run_pass()
        self.assertEqual(("review", 1), (self.status(), len(self.starts())))

    def test_the_pull_request_is_known_even_when_the_comment_fails(self):
        self.add()
        self.run_pass()
        self.finish()
        with self.change() as world:
            world["broken"] = ["comment"]
        self.assertEqual(1, self.run_pass())
        with self.change() as world:
            world["broken"] = []
        self.move(kind="review_reopened")
        self.run_pass()
        self.assertEqual(["--resume", JOBS[0], "--card", "t_1"], self.starts()[-1]["words"][2:])

    def test_a_failed_build_blocks_the_card_with_the_reason(self):
        self.add()
        self.run_pass()
        self.finish(status="failed", summary="Out of money.", stop_reason="budget", artifacts=[])
        self.run_pass()
        self.assertEqual(("blocked", f"Out of money. (budget, job {JOBS[0]})"), (self.status(), self.card()["said"]))

    def test_a_card_waits_while_the_builder_is_busy_or_the_day_is_used_up(self):
        self.add()
        now = 1_800_000_000
        with self.change() as world:
            world["start"] = [{"status": "blocked", "summary": "wait", "stop_reason": reason, "job_id": None}
                              for reason in ("busy", "daily_cap")] + world["start"]
        midnight = (now // 86400 + 1) * 86400
        for clock, starts, status in ((now, 1, "ready"), (now + 119, 1, "ready"), (now + 120, 2, "ready"),
                                      (midnight - 1, 2, "ready"), (midnight, 3, "running")):
            with mock.patch("board_dispatch.time.time", return_value=clock):
                self.assertEqual((0, status, starts), (self.run_pass(), self.status(), len(self.starts())))

    def test_a_refused_start_blocks_the_card(self):
        self.add()
        with self.change() as world:
            world["start"] = [{"status": "blocked", "summary": "not on the allowlist", "stop_reason": "usage", "job_id": None}]
        self.run_pass()
        self.assertEqual(("blocked", "not on the allowlist (usage, not started)"), (self.status(), self.card()["said"]))

    def test_a_running_build_is_kept_while_the_ops_box_is_away(self):
        self.add()
        self.run_pass()
        self.finish(status="failed", summary="no answer", stop_reason="unreachable", artifacts=[])
        self.assertEqual((1, "running"), (self.run_pass(), self.status()))
        self.finish()
        self.assertEqual((0, "review"), (self.run_pass(), self.status()))

    def test_a_start_without_an_answer_blocks_one_card_and_lets_the_others_wait(self):
        self.add("t_1")
        self.add("t_2")
        with self.change() as world:
            world["start"] = [{"status": "failed", "summary": "no answer", "stop_reason": "unreachable", "job_id": None}]
        self.run_pass()
        self.run_pass()
        self.assertEqual(("blocked", "ready", 1), (self.status("t_1"), self.status("t_2"), len(self.starts())))
        self.assertIn("the build may have started", self.card("t_1")["said"])

    def test_a_card_that_cannot_be_claimed_starts_nothing(self):
        self.add()
        with self.change() as world:
            world["broken"] = ["claim"]
        self.assertEqual((1, []), (self.run_pass(), self.starts()))

    def test_an_interrupted_start_does_not_build_twice(self):
        self.add(status="running")
        self.run_pass()
        self.assertEqual(("blocked", []), (self.status(), self.load()["calls"]))


if __name__ == "__main__":
    unittest.main()
