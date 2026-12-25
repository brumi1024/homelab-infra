#!/usr/bin/env python3
"""Turn cards that a person moved to Ready or To do on the Hermes board into change jobs. See docs/agent-dispatch.md.

One pass, started by a timer: hand finished builds back to their cards, then start the next card when none is building.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

ASSIGNEE = "builder"
AUTHOR = "board-dispatch"
JOB = re.compile(r"[0-9]{8}T[0-9]{6}Z-[0-9a-f]{6}")
REPO = re.compile(r"^\W*Repo\W*:\W*([a-z0-9][a-z0-9-]*)\W*$", re.IGNORECASE | re.MULTILINE)
# Longer than a build can take, because nothing renews the claim.
CLAIM_SECONDS = 6 * 3600
MAX_SUMMARY = 3000
NOT_APPROVED = "Not started: a build starts when a person moves the card to Ready or To do. Move it to Triage and back to Ready."
APPROVALS = {"unblocked", "review_reopened"}
# After one of these the card needs a new approval: it was handed back, or a model rewrote it.
ENDINGS = {"blocked", "block_loop_detected", "review_requested", "specified", "decomposed"}
HAND_BACKS = {"blocked", "block_loop_detected", "review_requested"}
BUSY_SECONDS = 600
# The note that says how long no card is worth trying, because the builder is busy or the day's builds are used up.
QUEUE = "queue"


class Failed(Exception):
    """A command did not do what was asked; the card stays as it is and the next pass tries again."""


@dataclass(frozen=True)
class Board:
    command: tuple[str, ...]

    def __call__(self, *words: str) -> str:
        done = subprocess.run([*self.command, "kanban", *words], capture_output=True, text=True, timeout=120)
        if done.returncode:
            raise Failed(f"kanban {words[0]}: {(done.stderr or done.stdout).strip()[:300]}")
        return done.stdout

    def cards(self, status: str) -> list[dict]:
        return json.loads(self("list", "--assignee", ASSIGNEE, "--status", status, "--json", "--sort", "created"))

    def details(self, card: str) -> dict:
        return json.loads(self("show", card, "--json"))

    def comment(self, card: str, text: str) -> None:
        self("comment", card, text, "--author", AUTHOR)


@dataclass(frozen=True)
class Dispatcher:
    command: tuple[str, ...]

    def __call__(self, *words: str, prompt: str = "") -> dict:
        done = subprocess.run([*self.command, *words], input=prompt, capture_output=True, text=True, timeout=300)
        try:
            result = json.loads(done.stdout)
            return {"status": str(result["status"]), "summary": str(result["summary"]), "job_id": result.get("job_id"),
                    "stop_reason": result.get("stop_reason"), "artifacts": result.get("artifacts") or []}
        except (ValueError, KeyError, TypeError) as error:
            raise Failed(f"agent-dispatch {words[0]}: no result (exit {done.returncode})") from error


class Notes:
    """What this script knows about a card and the board does not: its running job, and the job whose pull request is open."""

    def __init__(self, directory: Path):
        self.directory = directory
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)

    def read(self, card: str) -> dict:
        path = self.directory / f"{card}.json"
        return json.loads(path.read_text()) if path.exists() else {}

    def write(self, card: str, **fields: str | int | None) -> None:
        note = {name: value for name, value in (self.read(card) | fields).items() if value is not None}
        path = self.directory / f"{card}.json"
        if not note:
            path.unlink(missing_ok=True)
            return
        path.with_suffix(".new").write_text(json.dumps(note) + "\n")
        path.with_suffix(".new").replace(path)


def approved(details: dict) -> bool:
    """Whether a person moved the card to Ready or To do since it was last handed back.

    Hermes moves a card on from To do by itself. It also puts cards there, but only a move on the board's page has a requested status.
    """
    moved = approval = False
    for event in details["events"]:
        if event["kind"] == "status":
            payload = event.get("payload") or {}
            approval = payload.get("status") == "ready" or payload.get("requested_status") == "todo"
            moved = moved or approval
        elif event["kind"] in APPROVALS:
            approval = moved
        elif event["kind"] in ENDINGS:
            approval = False
    return approval


def request(details: dict, continues: bool) -> str:
    card = details["task"]
    text = f"{card['title']}\n\n{card['body']}\n"
    if continues:
        text += "\nThe card came back from review, and your branch holds the work so far.\n"
    handed_back = max((event["created_at"] for event in details["events"] if event["kind"] in HAND_BACKS), default=0)
    remarks = [comment["body"] for comment in details["comments"]
               if comment["created_at"] >= handed_back and comment["author"] != AUTHOR
               and not comment["body"].startswith("BLOCKED:")]
    if remarks:
        text += "\nRemarks on the card:\n\n" + "\n\n".join(remarks) + "\n"
    return text


def settle(board: Board, dispatch: Dispatcher, notes: Notes, card: dict) -> None:
    job = notes.read(card["id"]).get("job")
    if not job:
        board("block", card["id"], "The start of the build was interrupted. Move the card to Ready to try again.")
        return
    result = dispatch("--job", job)
    if result["stop_reason"] == "unreachable":
        raise Failed(result["summary"])
    if result["status"] == "running":
        return
    url = next((artifact["ref"] for artifact in result["artifacts"] if artifact.get("kind") == "pull_request"), None)
    summary = result["summary"][:MAX_SUMMARY]
    if result["status"] == "ok" and url:
        notes.write(card["id"], delivered=job)
        board("request-review", card["id"], "--force", "--summary", f"{summary}\n\n{url}")
        notes.write(card["id"], job=None)
        board.comment(card["id"], f"{url}\n\n{summary}")
        return
    give_up(board, notes, card, result, f"job {job}")


def give_up(board: Board, notes: Notes, card: dict, result: dict, place: str) -> None:
    reason = result["stop_reason"] or result["status"]
    board("block", card["id"], f"{result['summary'][:MAX_SUMMARY]} ({reason}, {place})")
    # A pull request that was closed cannot go on, so the next build starts anew.
    notes.write(card["id"], job=None, **({"delivered": None} if reason == "usage" else {}))


def start(board: Board, dispatch: Dispatcher, notes: Notes, card: dict) -> bool:
    """Start a build for the card; False when the next card may be tried instead."""
    note = notes.read(card["id"])
    if note.get("job"):
        # Its build is still on the way, whoever moved the card; the next pass settles it.
        board("claim", card["id"], "--ttl", str(CLAIM_SECONDS))
        return True
    details = board.details(card["id"])
    if not approved(details):
        if not any(comment["author"] == AUTHOR and comment["body"] == NOT_APPROVED for comment in details["comments"]):
            board.comment(card["id"], NOT_APPROVED)
        return False
    repo = REPO.search(card["body"] or "")
    if not repo:
        board("block", card["id"], "The card needs a line such as 'Repo: homelab-infra'.")
        return False

    # Claimed first, so a pass that dies on the way leaves a card that settle blocks, and never a second build.
    board("claim", card["id"], "--ttl", str(CLAIM_SECONDS))
    delivered = note.get("delivered")
    result = dispatch(repo[1].lower(), "change", *(("--resume", delivered) if delivered else ()),
                      prompt=request(details, bool(delivered)))
    job = str(result["job_id"])
    if result["status"] == "running" and JOB.fullmatch(job):
        notes.write(card["id"], job=job)
        print(f"{card['id']} builds as {job}")
        return True
    if result["stop_reason"] in ("busy", "daily_cap"):
        now = int(time.time())
        notes.write(QUEUE, until=now + BUSY_SECONDS if result["stop_reason"] == "busy" else (now // 86400 + 1) * 86400)
        board("reclaim", card["id"], "--reason", result["summary"])
        print(f"{card['id']} waits: {result['summary']}")
        return True
    if result["stop_reason"] == "unreachable":
        # The build may have started, so a person decides; the other cards wait instead of failing one by one.
        notes.write(QUEUE, until=int(time.time()) + BUSY_SECONDS)
        give_up(board, notes, card, result, "the build may have started")
        return True
    give_up(board, notes, card, result, "not started")
    return False


def main() -> int:
    environment = os.environ.get
    board = Board(tuple(shlex.split(environment("BOARD_DISPATCH_HERMES", str(Path.home() / ".local/bin/hermes")))))
    dispatch = Dispatcher(tuple(shlex.split(
        environment("BOARD_DISPATCH_COMMAND", "sudo -n -u agent /usr/local/bin/agent-dispatch"))))
    notes = Notes(Path(environment("BOARD_DISPATCH_STATE", str(Path.home() / ".local/state/board-dispatch"))))
    failures = 0
    try:
        for card in board.cards("running"):
            try:
                settle(board, dispatch, notes, card)
            except (Failed, subprocess.TimeoutExpired) as error:
                failures += 1
                print(f"board_dispatch: {card['id']}: {error}", file=sys.stderr)
        if not board.cards("running") and notes.read(QUEUE).get("until", 0) <= time.time():
            for card in board.cards("ready"):
                if start(board, dispatch, notes, card):
                    break
    except (Failed, subprocess.TimeoutExpired) as error:
        failures += 1
        print(f"board_dispatch: {error}", file=sys.stderr)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
