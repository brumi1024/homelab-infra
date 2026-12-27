#!/usr/bin/env python3
"""Turn cards that a person moved to Ready or To do on the Hermes board into change jobs. See docs/agent-dispatch.md.

A pass hands finished builds back to their cards, closes those whose pull request is merged and deployed, and starts the next ones where a slot is free, one for each repository.
A captured idea gets a proposed text as a comment, which changes nothing until a person takes it over; with BOARD_DISPATCH_CARDS it goes to the tracker instead.
A timer or the board's page starts the first pass; while something builds, more follow, so that a new card or an end is seen in seconds.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

ASSIGNEE = "builder"
AUTHOR = "board-dispatch"
# What these write on a card is for a person, so no build gets it as a remark.
MACHINES = {AUTHOR, "board-triage"}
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
BUSY_SECONDS = 120
PASS_SECONDS = 15
HEARTBEAT_SECONDS = 60
# The note that says how long no card is worth trying, because the builder is busy or the day's builds are used up.
QUEUE = "queue"
OUTLINES = "outlines"
# The first line of a card that the board's page or the phone's share sheet made.
CAPTURED = "Captured from the phone."
# The board's page finds the proposal by this line and the ones after it.
SUGGESTED = "Suggested text. Nothing changes until you take it over."
# The note that says how long no captured idea goes to the tracker, because the last one did not get there.
FILINGS = "filings"
RETRY_SECONDS = 600
HOUSE, INBOX = "ha-config", "inbox"
# What cards.py takes, and the title when no other one passes there.
MAX_TITLE, MAX_TITLE_BYTES, MAX_COMMENT = 120, 255, 8000
# Why it refuses something for what it is, so that asking again changes nothing.
FINAL = {"usage", "hidden_title", "hidden_body"}
UNTITLED = "A captured idea"


class Failed(Exception):
    """A command did not do what was asked; the card stays as it is and the next pass tries again."""


class Refused(Exception):
    """The tracker does not take this, however often it is asked."""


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

    def heartbeat(self, card: str, note: str) -> None:
        """Only for show, so a failure changes nothing."""
        with contextlib.suppress(Failed, subprocess.TimeoutExpired):
            self("heartbeat", card, "--note", note)


@dataclass(frozen=True)
class Dispatcher:
    command: tuple[str, ...]

    def __call__(self, *words: str, prompt: str = "") -> dict:
        done = subprocess.run([*self.command, *words], input=prompt, capture_output=True, text=True, timeout=300)
        try:
            result = json.loads(done.stdout)
            return {"status": str(result["status"]), "summary": str(result["summary"]), "job_id": result.get("job_id"),
                    "stop_reason": result.get("stop_reason"), "artifacts": result.get("artifacts") or [],
                    "review": result.get("review"), "outline": result.get("outline"), "card": result.get("card")}
        except (ValueError, KeyError, TypeError) as error:
            raise Failed(f"agent-dispatch {words[0]}: no result (exit {done.returncode})") from error

    def progress(self, job: str) -> str:
        """One line about a running build, for a person."""
        done = subprocess.run([*self.command, "--status", job], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
        try:
            state = json.loads(done.stdout)
            cost = f", {float(state['cost_usd']):.2f} USD" if state["cost_usd"] is not None else ""
            return f"{str(state['phase'])[:20]}, turn {int(state['turn'])} of {int(state['max_turns'])}, {int(state['elapsed_s']) // 60} min{cost}"
        except (ValueError, KeyError, TypeError):
            return "building"


class Notes:
    """What this script knows about a card and the board does not: its running job, and the job whose pull request is open."""

    def __init__(self, directory: Path):
        self.directory = directory
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)

    def read(self, card: str) -> dict:
        path = self.directory / f"{card}.json"
        return json.loads(path.read_text()) if path.exists() else {}

    def write(self, card: str, **fields: str | int | dict | None) -> None:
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


def repository(card: dict) -> str | None:
    named = REPO.search(card["body"] or "")
    return named[1].lower() if named else None


def request(details: dict, continues: bool) -> str:
    card = details["task"]
    text = f"{card['title']}\n\n{card['body']}\n"
    if continues:
        text += "\nThe card came back from review, and your branch holds the work so far.\n"
    handed_back = max((event["created_at"] for event in details["events"] if event["kind"] in HAND_BACKS), default=0)
    remarks = [comment["body"] for comment in details["comments"]
               if comment["created_at"] >= handed_back and comment["author"] not in MACHINES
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
        if time.time() - notes.read(card["id"]).get("beat", 0) >= HEARTBEAT_SECONDS:
            notes.write(card["id"], beat=int(time.time()))
            board.heartbeat(card["id"], dispatch.progress(job))
        return
    url = next((artifact["ref"] for artifact in result["artifacts"] if artifact.get("kind") == "pull_request"), None)
    summary = result["summary"][:MAX_SUMMARY]
    if isinstance(result["review"], dict) and result["review"].get("risk"):
        summary += f"\n\nReview: risk {result['review']['risk']}, {len(result['review'].get('findings') or [])} finding(s)."
    if result["status"] == "ok" and url:
        notes.write(card["id"], delivered=job)
        board("request-review", card["id"], "--force", "--summary", f"{summary}\n\n{url}")
        notes.write(card["id"], job=None, beat=None)
        board.comment(card["id"], f"{url}\n\n{summary}")
        return
    give_up(board, notes, card, result, f"job {job}")


def give_up(board: Board, notes: Notes, card: dict, result: dict, place: str) -> None:
    reason = result["stop_reason"] or result["status"]
    board("block", card["id"], f"{result['summary'][:MAX_SUMMARY]} ({reason}, {place})")
    # A pull request that was closed cannot go on, so the next build starts anew.
    notes.write(card["id"], job=None, beat=None, **({"delivered": None} if reason == "usage" else {}))


def delivered_pulls(file: Path) -> dict[str, dict]:
    """The pull requests that estate-status reports, by the job that opened or continued them."""
    try:
        pulls = json.loads(file.read_text())["pulls"]
        return {job: pull for pull in pulls for job in pull.get("jobs") or [] if JOB.fullmatch(job)}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}


def close(board: Board, notes: Notes, card: dict, pulls: dict[str, dict]) -> None:
    """Move a card from Review to Done once its change is where it should be; without a merge a person decides."""
    note = notes.read(card["id"])
    pull = pulls.get(note.get("delivered", ""))
    if not pull:
        return
    if pull.get("state") == "merged" and pull.get("deploy") in ("none", "done"):
        where = " ".join(str(pull.get("deploy_note") or "").split())[:300]
        board("complete", card["id"], "--force", "--summary", f"Merged{' and deployed' if pull['deploy'] == 'done' else ''}. {where}".strip())
        notes.write(card["id"], delivered=None)
        print(f"{card['id']} is done")
    elif pull.get("state") == "closed":
        notes.write(card["id"], delivered=None)
        board.comment(card["id"], "The pull request was closed without a merge, so this card stays here. Archive it, or resume it to build anew.")


STARTED, NEXT, WAIT = "started", "next", "wait"


def start(board: Board, dispatch: Dispatcher, notes: Notes, card: dict) -> str:
    """Start a build for the card, or say whether the next card may be tried or all have to wait."""
    note = notes.read(card["id"])
    if note.get("job"):
        # Its build is still on the way, whoever moved the card; the next pass settles it.
        board("claim", card["id"], "--ttl", str(CLAIM_SECONDS))
        return STARTED
    details = board.details(card["id"])
    if not approved(details):
        if not any(comment["author"] == AUTHOR and comment["body"] == NOT_APPROVED for comment in details["comments"]):
            board.comment(card["id"], NOT_APPROVED)
        return NEXT
    repo = repository(card)
    if not repo:
        board("block", card["id"], "The card needs a line such as 'Repo: homelab-infra'.")
        return NEXT

    # Claimed first, so a pass that dies on the way leaves a card that settle blocks, and never a second build.
    board("claim", card["id"], "--ttl", str(CLAIM_SECONDS))
    delivered = note.get("delivered")
    result = dispatch(repo, "change", *(("--resume", delivered) if delivered else ()), "--card", card["id"],
                      prompt=request(details, bool(delivered)))
    job = str(result["job_id"])
    if result["status"] == "running" and JOB.fullmatch(job):
        notes.write(card["id"], job=job)
        print(f"{card['id']} builds as {job}")
        with contextlib.suppress(Failed, subprocess.TimeoutExpired):
            board.comment(card["id"], f"{'Continues' if delivered else 'Builds'} as job {job}.")
        return STARTED
    if result["stop_reason"] in ("busy", "daily_cap"):
        now = int(time.time())
        notes.write(QUEUE, until=now + BUSY_SECONDS if result["stop_reason"] == "busy" else (now // 86400 + 1) * 86400)
        board("reclaim", card["id"], "--reason", result["summary"])
        print(f"{card['id']} waits: {result['summary']}")
        return WAIT
    if result["stop_reason"] == "unreachable":
        # The build may have started, so a person decides; the other cards wait instead of failing one by one.
        notes.write(QUEUE, until=int(time.time()) + BUSY_SECONDS)
        give_up(board, notes, card, result, "the build may have started")
        return WAIT
    give_up(board, notes, card, result, "not started")
    return NEXT


def one_pass(board: Board, dispatch: Dispatcher, notes: Notes, builds: int, status: Path) -> tuple[int, bool]:
    """How many steps failed, and whether something builds."""
    failures, building = 0, []
    try:
        for card in board.cards("running"):
            try:
                settle(board, dispatch, notes, card)
            except (Failed, subprocess.TimeoutExpired) as error:
                failures += 1
                print(f"board_dispatch: {card['id']}: {error}", file=sys.stderr)
        if pulls := delivered_pulls(status):
            for card in board.cards("review"):
                try:
                    close(board, notes, card, pulls)
                except (Failed, subprocess.TimeoutExpired) as error:
                    failures += 1
                    print(f"board_dispatch: {card['id']}: {error}", file=sys.stderr)
        building = [repository(card) for card in board.cards("running")]
        if notes.read(QUEUE).get("until", 0) > time.time():
            return failures, bool(building)
        # A card that somebody moved during its build comes first, because its slot is taken already.
        for card in sorted(board.cards("ready"), key=lambda card: not notes.read(card["id"]).get("job")):
            if len(building) >= builds:
                break
            repo = repository(card)
            if repo in building:
                continue
            outcome = start(board, dispatch, notes, card)
            if outcome == WAIT:
                break
            if outcome == STARTED:
                building.append(repo)
    except (Failed, subprocess.TimeoutExpired) as error:
        failures += 1
        print(f"board_dispatch: {error}", file=sys.stderr)
    return failures, bool(building)


def suggest(board: Board, dispatch: Dispatcher, notes: Notes) -> None:
    """Propose a text for one captured card. It is a comment of this script, so no build ever gets to read it."""
    now = int(time.time())
    if notes.read(OUTLINES).get("until", 0) > now:
        return
    try:
        for card in board.cards("triage"):
            if CAPTURED not in (card["body"] or "").splitlines() or notes.read(card["id"]):
                continue
            # Noted first, so that a card costs at most once.
            notes.write(card["id"], outlined=now)
            result = dispatch("board", "outline", prompt=f"{card['title']}\n\n{card['body']}")
            if result["stop_reason"] in ("busy", "daily_cap"):
                notes.write(card["id"], outlined=None)
                notes.write(OUTLINES, until=now + BUSY_SECONDS if result["stop_reason"] == "busy" else (now // 86400 + 1) * 86400)
            elif outline := result["outline"]:
                repo = f"\nRepo: {outline['repo']}" if outline["repo"] else ""
                board.comment(card["id"], f"{SUGGESTED}\n\nTitle: {outline['title']}{repo}\n\n{outline['body']}")
            else:
                print(f"board_dispatch: no text for {card['id']}: {result['summary']}", file=sys.stderr)
            return
    except (Failed, subprocess.TimeoutExpired, KeyError, TypeError) as error:
        print(f"board_dispatch: no text proposed: {error}", file=sys.stderr)


def comments(head: str, text: str) -> list[str]:
    """A text as comments that each fit, cut between lines or words where there are any."""
    parts, most = [], MAX_COMMENT - len(head) - 30
    while len(text) > most:
        cut = next((at for sign in "\n " if (at := text.rfind(sign, most // 2, most)) > 0), most)
        parts.append(text[:cut])
        text = text[cut:]
    parts.append(text)
    return [f"{head}{f', part {number} of {len(parts)}' if len(parts) > 1 else ''}:\n\n{part}" for number, part in enumerate(parts, 1)]


def draft(card: dict, outline: dict | None, why: str) -> dict:
    """What to file for a captured idea: the titles in the order in which they are tried, the text, and the comments after it."""
    body = card["body"] or ""
    repo = repository(card) or (outline["repo"] if outline else "")
    titles = [" ".join(title.split())[:MAX_TITLE].encode()[:MAX_TITLE_BYTES].decode(errors="ignore").strip()
              for title in (outline["title"] if outline else "", card["title"], UNTITLED)]
    text = outline["body"] if outline else f"No text was proposed, because {why}. The first comment has the words as they were captured."
    captured = re.sub(rf"^{re.escape(CAPTURED)}$\n*", "", body, count=1, flags=re.MULTILINE).strip() or card["title"]
    # The same words of one day are one idea, also when the phone sent them twice.
    day = time.strftime("%Y-%m-%d", time.gmtime(card.get("created_at") or time.time()))
    return {"key": f"capture:{day}:{hashlib.sha256(captured.encode()).hexdigest()[:32]}", "where": HOUSE if repo == HOUSE else INBOX,
            "titles": [title for title in titles if title], "body": f"Repo: {repo}\n\n{text}" if repo not in ("", HOUSE) else text,
            "comments": comments("As captured", captured), "replaced": False, "filed": None, "said": 0, "told": False}


def accepted(result: dict, what: str) -> None:
    if result["status"] != "ok":
        raise (Refused if result["stop_reason"] in FINAL else Failed)(f"{what}: {result['summary']}")


def file_capture(board: Board, dispatch: Dispatcher, notes: Notes, card: str, plan: dict) -> None:
    """Bring one captured idea to the tracker. Each step is noted, and the card leaves the board after the last one."""
    while not plan["filed"]:
        sent = {"key": plan["key"], "where": plan["where"], "title": plan["titles"][0], "body": plan["body"]}
        result = dispatch("card", "new", prompt=json.dumps(sent, ensure_ascii=False))
        if result["status"] == "ok":
            plan["filed"] = {name: result["card"][name] for name in ("where", "number", "url")}
        elif result["stop_reason"] == "hidden_title" and len(plan["titles"]) > 1:
            plan["comments"] += comments("A title that is not plain", plan["titles"].pop(0))
        elif result["stop_reason"] == "hidden_body" and not plan["replaced"]:
            plan["comments"] += comments("The text as it was proposed", plan["body"])
            plan["replaced"] = True
            plan["body"] = (f"The proposed text is not plain: {result['summary'].partition(',')[0]}.\n"
                            "The first comment has the words as they were captured, and a later one has the proposed text.")
        else:
            accepted(result, "not filed")
        notes.write(card, draft=plan)
    where, number, url = plan["filed"].values()
    for text in plan["comments"][plan["said"]:]:
        result = dispatch("card", "comment", where, str(number), prompt=text)
        accepted(result, f"no comment on {where} {number}")
        plan["said"] += 1
        notes.write(card, draft=plan)
    if not plan["told"]:
        board.comment(card, f"This is a card of the tracker now: {url}")
        plan["told"] = True
        notes.write(card, draft=plan)
    board("archive", card)
    notes.write(card, asked=None, draft=None)
    print(f"{card} is {where} {number}")


def bring(board: Board, dispatch: Dispatcher, notes: Notes) -> None:
    """File the captured ideas, and ask for a text for one of them; one that does not get there stays on the board and is tried again."""
    now = int(time.time())
    if notes.read(FILINGS).get("until", 0) > now:
        return
    wait, asked = 0, False
    try:
        captured = [card for card in board.cards("triage") if CAPTURED in (card["body"] or "").splitlines()]
    except (Failed, subprocess.TimeoutExpired, ValueError) as error:
        print(f"board_dispatch: no captured ideas: {error}", file=sys.stderr)
        return
    for card in captured:
        note = notes.read(card["id"])
        # One with another note was proposed or built on the board, or the tracker refused it, and stays there.
        if note and "asked" not in note or not note and asked:
            continue
        try:
            if not note:
                asked = True
                # Noted first, so that a card costs at most once.
                notes.write(card["id"], asked=now)
                result = dispatch("board", "outline", prompt=f"{card['title']}\n\n{card['body']}")
                if result["stop_reason"] in ("busy", "unreachable"):
                    notes.write(card["id"], asked=None)
                    wait = max(wait, BUSY_SECONDS)
                    continue
                why = "the texts of this day are used up" if result["stop_reason"] == "daily_cap" else "the model gave none"
                note = {"draft": draft(card, result["outline"], why)}
            elif "draft" not in note:
                note = {"draft": draft(card, None, "the request for it was interrupted")}
            notes.write(card["id"], draft=note["draft"])
            try:
                file_capture(board, dispatch, notes, card["id"], note["draft"])
            except Refused as refused:
                filed = note["draft"]["filed"]
                board.comment(card["id"], f"This did not get to the tracker as a whole: {refused}. It stays here, and nothing tries it again."
                              + (f" The tracker has {filed['url']}." if filed else ""))
                notes.write(card["id"], asked=None, draft=None, refused=now)
                print(f"board_dispatch: {card['id']} stays on the board: {refused}", file=sys.stderr)
        except (Failed, subprocess.TimeoutExpired, KeyError, TypeError, ValueError) as error:
            wait = RETRY_SECONDS
            print(f"board_dispatch: {card['id']} stays on the board for now: {error}", file=sys.stderr)
    if wait:
        notes.write(FILINGS, until=now + wait)


def watch(one: Callable[[], tuple[int, bool]], seconds: int) -> int:
    """Pass after pass while something builds; a failure ends it, and the timer tries again."""
    deadline = time.monotonic() + seconds
    while True:
        failures, building = one()
        if failures or not building or time.monotonic() + PASS_SECONDS > deadline:
            return failures
        time.sleep(PASS_SECONDS)


def main() -> int:
    environment = os.environ.get
    board = Board(tuple(shlex.split(environment("BOARD_DISPATCH_HERMES", str(Path.home() / ".local/bin/hermes")))))
    dispatch = Dispatcher(tuple(shlex.split(
        environment("BOARD_DISPATCH_COMMAND", "sudo -n -u agent /usr/local/bin/agent-dispatch"))))
    notes = Notes(Path(environment("BOARD_DISPATCH_STATE", str(Path.home() / ".local/state/board-dispatch"))))
    builds = int(environment("BOARD_DISPATCH_BUILDS", "1"))
    status = Path(environment("BOARD_STATUS_FILE", "/srv/agent-hub/status/status.json"))

    def one() -> tuple[int, bool]:
        ended = one_pass(board, dispatch, notes, builds, status)
        if environment("BOARD_DISPATCH_OUTLINES") == "1":
            (bring if environment("BOARD_DISPATCH_CARDS") == "1" else suggest)(board, dispatch, notes)
        return ended

    failures = watch(one, int(environment("BOARD_DISPATCH_WATCH_SECONDS", "0")))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
