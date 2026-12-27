#!/usr/bin/env python3
"""File cards as issues, comment on them, and show the open ones to the brain. See docs/cards.md.

`new` and `comment` serve the brain through agent-dispatch, `file` is a CARD_COMMAND for the programs of this machine,
and `publish` sends the open cards to the brain. All of them answer to the settings in one file.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import http.client
import json
import os
import re
import shlex
import subprocess
import sys
import time
import unicodedata
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path

from build_change import Config, Stop
from forgejo_client import Filer, login
from plain_text import MAX_TEXT, refusal
from web_read import clean

PLACES = HOUSE, INBOX = ("ha-config", "inbox")
SETTINGS = {HOUSE: "CARDS_HA_CONFIG", INBOX: "CARDS_INBOX"}
KEY = re.compile(r"[a-z0-9:._-]{1,120}")
NUMBER = re.compile(r"[1-9][0-9]{0,8}")
MAX_BYTES = 16384
MAX_TITLE = 120
# Forgejo cuts a longer one.
MAX_TITLE_BYTES = 255
HIDDEN = ("C", "Zl", "Zp")
HOUR, DAY = 3600, 86400
# What each way in may send in an hour and in a day, so that a brain that files without end leaves room for the findings of this machine.
LIMITS = {"new": (20, 60), "comment": (40, 120), "file": (60, 200)}
KEPT_DAYS = 400
LOCK_SECONDS = 20
MAX_CARDS = 200
MAX_SNAPSHOT = 256 * 1024 - 1024
BROKEN = (RuntimeError, OSError, ValueError, KeyError, TypeError, http.client.HTTPException)


class Refused(Exception):
    """Why nothing was sent; `reason` is its name for a program."""

    def __init__(self, summary: str, reason: str = "usage", code: int = 2):
        super().__init__(summary)
        self.reason, self.code = reason, code


@dataclass(frozen=True)
class Card:
    key: str
    where: str
    title: str
    body: str
    # What the body cannot say, for the first comment.
    note: str = ""


def one_object(raw: bytes, names: set[str]) -> dict[str, str]:
    if len(raw) > MAX_BYTES:
        raise Refused(f"the card is larger than {MAX_BYTES} bytes")
    try:
        card = json.loads(raw.decode())
    except (ValueError, RecursionError):
        raise Refused("the card is not one JSON object") from None
    if not isinstance(card, dict) or set(card) != names or not all(isinstance(text, str) for text in card.values()):
        raise Refused(f"a card is an object with the texts {', '.join(sorted(names))} and nothing else")
    try:
        "".join(card.values()).encode()
    except UnicodeEncodeError:
        raise Refused("the card has half a character, which is no text") from None
    if not KEY.fullmatch(card["key"]):
        raise Refused("the key is 1 to 120 of a-z, 0-9, colon, dot, underscore and dash")
    if len(card["body"]) > MAX_TEXT:
        raise Refused(f"the body is longer than {MAX_TEXT} characters")
    return card | {"body": card["body"].replace("\r\n", "\n").replace("\r", "\n")}


def from_brain(raw: bytes) -> Card:
    card = Card(**one_object(raw, {"key", "where", "title", "body"}))
    if card.where not in PLACES:
        raise Refused(f"where is one of {', '.join(PLACES)}")
    if card.title != card.title.strip() or len(card.title.splitlines()) != 1 or len(card.title) > MAX_TITLE or len(card.title.encode()) > MAX_TITLE_BYTES:
        raise Refused(f"the title is one line of 1 to {MAX_TITLE} characters, at most {MAX_TITLE_BYTES} bytes, with no space around it")
    if found := refusal(card.title, card.body):
        place, what = found
        raise Refused(f"the {place} has {what}, and a card has to be plain text; nothing was filed", f"hidden_{place}")
    return card


def block(text: str) -> str:
    """A text as it was written, in a code block that it cannot end, without what nobody could see."""
    text = clean(text).rstrip()
    fence = "`" * max(3, 1 + max(map(len, re.findall("`+", text)), default=0))
    return f"{fence}\n{text}\n{fence}"


def comment_of(text: str) -> str:
    """The comment for a text: itself when it is plain, and otherwise a code block, so that its source says no more than its page."""
    text = clean(text).strip("\n").rstrip()
    if found := refusal("", text):
        return f"This comment has {found[1]}, so it stands here as it was written:\n\n{block(text)}"
    # In a code block a name notifies nobody.
    return re.sub(r"(?<!\w)@(?=\w)", "@\u200b", text)


def from_program(raw: bytes) -> Card:
    """Take a finding for the inbox; one that is not plain is filed all the same, with its text in the first comment."""
    sent = one_object(raw, {"key", "title", "body"})
    stand_in = f"Card {sent['key']}"[:MAX_TITLE]
    title = " ".join(sent["title"].split())[:MAX_TITLE].encode()[:MAX_TITLE_BYTES].decode(errors="ignore").strip()
    body = "".join(sign for sign in sent["body"] if sign in "\n\t" or not unicodedata.category(sign).startswith(HIDDEN))
    card = Card(sent["key"], INBOX, title or stand_in, body)
    notes = []
    while found := refusal(card.title, card.body):
        place, what = found
        if place == "title":
            notes.append(f"The title as it was sent, which has {what}:\n\n{block(card.title)}")
            card = replace(card, title=stand_in)
        else:
            notes.append(f"The text as it was sent, which has {what}:\n\n{block(card.body)}")
            card = replace(card, body=f"The text of this card is not plain: it has {what}.\nThe first comment has it as it was sent.")
    return replace(card, note="\n\n".join(notes))


class Store:
    """What was filed under which key, and how often; one process at a time changes it."""

    def __init__(self, folder: Path):
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.folder, self.file, self.changed = folder, folder / "filed.json", folder / "changed"
        self.cards: dict[str, dict] = {}
        self.sent: dict[str, list[float]] = {}

    @contextmanager
    def locked(self) -> Iterator[Store]:
        with (self.folder / "lock").open("w") as lock:
            until = time.monotonic() + LOCK_SECONDS
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() > until:
                        raise Refused("another card is being filed; try again", "busy", 1) from None
                    time.sleep(0.2)
            known = json.loads(self.file.read_text()) if self.file.exists() else {"cards": {}, "sent": {}}
            self.cards, self.sent = known["cards"], known["sent"]
            yield self

    def save(self) -> None:
        now = time.time()
        # An unpaid note stays, however old it is.
        self.cards = {key: card for key, card in self.cards.items() if now - card["at"] < KEPT_DAYS * DAY or card["note"]}
        new = self.file.with_suffix(".new")
        new.write_text(json.dumps({"cards": self.cards, "sent": self.sent}, ensure_ascii=False) + "\n")
        new.replace(self.file)

    def recent(self, way: str) -> list[float]:
        now = time.time()
        return [at for at in self.sent.get(way, []) if now - DAY < at <= now]

    def check(self, way: str) -> None:
        now, times = time.time(), self.recent(way)
        for most, seconds, name in zip(LIMITS[way], (HOUR, DAY), ("hourly_cap", "daily_cap"), strict=True):
            if sum(at > now - seconds for at in times) >= most:
                raise Refused(f"the limit of {most} in {'an hour' if seconds == HOUR else 'a day'} is reached; nothing was sent", name, 1)

    def count(self, way: str) -> None:
        self.sent[way] = [*self.recent(way), time.time()]
        self.save()

    def tell(self) -> None:
        """The snapshot is out of date; a unit watches this file."""
        self.changed.write_text(f"{time.time()}\n")


class Tracker:
    def __init__(self, settings: dict[str, str]):
        self.url, self.repos = settings["CARDS_FORGEJO_URL"].rstrip("/"), {place: settings[name] for place, name in SETTINGS.items()}
        self.clients = {place: Filer(self.url, repo, settings["CARDS_TOKEN"]) for place, repo in self.repos.items()}

    def link(self, where: str, number: int) -> str:
        return f"{self.url}/{self.repos[where]}/issues/{number}"

    def writer(self, where: str) -> Filer:
        """The owner's comments reach a builder, so a token with the owner's rights files nothing."""
        client = self.clients[where]
        known = client.get("")
        if known["permissions"]["admin"]:
            raise Refused("the token may administer the repository, as the owner's may; cards need one of the automation's account", "setup", 1)
        # Forgejo then answers 404 to every issue, as if each was deleted.
        if not known["has_issues"]:
            raise Refused(f"the repository of {where} has its issues switched off", "setup", 1)
        return client

    def find(self, entry: dict, taken: set[int]) -> int:
        """Return the issue that an interrupted filing left, or 0."""
        after = datetime.fromtimestamp(entry["at"] - HOUR, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        same = [issue["number"] for issue in self.clients[entry["where"]].pages("issues", state="all", type="issues", since=after)
                if digest(entry["where"], issue["title"], issue["body"]) == entry["digest"] and issue["number"] not in taken]
        return min(same, default=0)


def say(client: Filer, number: int, text: str) -> bool:
    """Comment, unless the card has this very comment."""
    if any(comment["body"] == text for comment in client.get(f"issues/{number}/comments") or []):
        return False
    client.comment(number, text)
    return True


def digest(where: str, title: str, body: str) -> str:
    return hashlib.sha256(json.dumps([where, title, body]).encode()).hexdigest()


def gone(error: BaseException) -> bool:
    return getattr(error.__cause__, "code", 0) == 404


def settle(tracker: Tracker, store: Store) -> None:
    """Write the first comments that are still owed; one that fails stays owed and holds nothing up."""
    for entry in [entry for entry in store.cards.values() if entry["note"] and entry["number"]]:
        client = None
        try:
            client = tracker.writer(entry["where"])
            say(client, entry["number"], entry["note"])
        except (Refused, *BROKEN) as error:
            # Only once the repository has answered is a 404 about the issue.
            if not client or not gone(error):
                print(f"cards: {entry['where']} {entry['number']} still waits for its first comment: {type(error).__name__}", file=sys.stderr)
                continue
        entry["note"] = ""
        store.save()
        store.tell()


def file_card(tracker: Tracker, store: Store, way: str, card: Card) -> dict:
    """File a card once for its key; a key that is known changes nothing."""
    # The brain and the programs have keys of their own, so that a card of the brain cannot stand in for a finding.
    name = f"{way} {card.key}"
    entry, wanted, new = store.cards.get(name), digest(card.where, card.title, card.body), False
    if not entry or not entry["number"]:
        store.check(way)
        # Each try of the brain counts, because it makes requests. One of a program counts once it sends, so that failures leave room for the next finding.
        if way == "new":
            store.count(way)
        client = tracker.writer(card.where)
        number = tracker.find(entry, {known["number"] for known in store.cards.values() if known["where"] == entry["where"]}) if entry else 0
        if new := not number:
            entry = {"where": card.where, "number": 0, "at": time.time(), "digest": wanted, "note": card.note}
            # Written before the issue exists, so that an interrupted filing is looked for and not repeated.
            store.cards[name] = entry
            store.save()
            if way == "file":
                store.count(way)
            number = client.new(card.title, card.body)["number"]
        entry["number"] = number
        store.save()
        store.tell()
    where, number = entry["where"], entry["number"]
    said = "filed" if new else "filed earlier" if entry["digest"] == wanted else "filed earlier with another text, which stays"
    return {"summary": f"{where} {number}: {said}", "card": {"where": where, "number": number, "url": tracker.link(where, number), "new": new}}


def comment_card(tracker: Tracker, store: Store, where: str, number: str, raw: bytes) -> dict:
    if where not in PLACES or not NUMBER.fullmatch(number):
        raise Refused(f"a comment names a place, {' or '.join(PLACES)}, and the number of a card there")
    if len(raw) > 2 * MAX_BYTES:
        raise Refused(f"the comment is larger than {2 * MAX_BYTES} bytes")
    text = raw.decode(errors="replace")
    if len(text) > MAX_TEXT:
        raise Refused(f"the comment is longer than {MAX_TEXT} characters")
    if not (text := comment_of(text)):
        raise Refused("the comment is empty")
    store.check("comment")
    store.count("comment")
    client = tracker.writer(where)
    try:
        issue = client.get(f"issues/{number}")
    except RuntimeError as error:
        if not gone(error):
            raise
        raise Refused(f"{where} has no card {number}") from None
    if issue["pull_request"] is not None:
        raise Refused(f"{where} {number} is a pull request and no card")
    if new := say(client, int(number), text):
        store.tell()
    return {"summary": f"{where} {number}: {'commented' if new else 'it has this comment already'}",
            "card": {"where": where, "number": int(number), "url": tracker.link(where, int(number)), "new": new}}


def snapshot(tracker: Tracker, cut: Callable[[str, int, int], str]) -> dict:
    """Return the open cards of both places, the last changed one first; one place that fails is no snapshot."""
    found = [(where, issue) for where, client in tracker.clients.items() for issue in client.pages("issues", state="open", type="issues")]
    found.sort(key=lambda each: each[1]["updated_at"], reverse=True)
    cards = []
    for where, issue in found[:MAX_CARDS]:
        comments = tracker.clients[where].get(f"issues/{issue['number']}/comments") if issue["comments"] else []
        cards.append({"where": where, "number": issue["number"], "title": cut(issue["title"], 1, 300), "by": cut(login(issue["user"]), 1, 60),
                      "labels": [cut(label["name"], 1, 60) for label in issue["labels"][:20]], "url": tracker.link(where, issue["number"]),
                      "created_at": issue["created_at"], "updated_at": issue["updated_at"], "body": cut(issue["body"], 60, 2000), "comments": len(comments),
                      "last": [{"by": cut(login(comment["user"]), 1, 60), "at": comment["created_at"], "text": cut(comment["body"], 30, 800)} for comment in comments[-3:]]})
    return {"v": 1, "at": int(time.time()), "cards": cards, "left_out": len(found) - len(cards)}


def shorten(cards: list[dict], body: int, comment: int) -> None:
    for card in cards:
        card["body"] = card["body"][:body]
        for said in card["last"]:
            said["text"] = said["text"][:comment]


def fit(content: dict) -> bytes:
    """The snapshot as bytes that the gate takes: long texts go first, then the cards that nobody touched for longest."""
    for body, comment in ((2000, 800), (800, 300), (300, 150), (120, 60)):
        shorten(content["cards"], body, comment)
        if len(raw := json.dumps(content, ensure_ascii=False).encode()) <= MAX_SNAPSHOT:
            return raw
    while len(raw := json.dumps(content, ensure_ascii=False).encode()) > MAX_SNAPSHOT:
        content["cards"].pop()
        content["left_out"] += 1
    return raw


def cutter(home: Path) -> Callable[[str, int, int], str]:
    """Return what makes a text fit to leave: no secret, no private detail, and at most so many lines and characters."""
    cleaner = Config.load(home / ".config/agent-dispatch").cleaner
    return lambda text, lines, most: "\n".join(cleaner(line, most) for line in (text or "").split("\n")[:lines]).strip()[:most]


def publish(tracker: Tracker, store: Store, command: list[str], home: Path) -> int:
    cut = cutter(home)
    with suppress(Refused), store.locked():
        settle(tracker, store)
    for _ in range(3):
        before = store.changed.stat().st_mtime_ns if store.changed.exists() else 0
        done = subprocess.run(command, input=fit(snapshot(tracker, cut)), capture_output=True, timeout=60)
        if done.returncode:
            print(f"cards: not sent: {cut(done.stderr.decode(errors='replace'), 1, 300)}", file=sys.stderr)
            return 1
        # The unit that watches the file does not see a change while this runs.
        if before == (store.changed.stat().st_mtime_ns if store.changed.exists() else 0):
            break
    return 0


def read_settings(file: Path) -> dict[str, str]:
    try:
        settings = dict(re.findall(r"^(CARDS_[A-Z_]+)=(.*?)[ \t]*$", file.read_text(), re.MULTILINE))
    except OSError:
        raise Refused(f"{file} cannot be read", "setup", 1) from None
    if missing := [name for name in ("CARDS_FORGEJO_URL", "CARDS_TOKEN", *SETTINGS.values()) if not settings.get(name)]:
        raise Refused(f"{file} has no {', '.join(missing)}", "setup", 1)
    if any(not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", settings[name]) for name in SETTINGS.values()):
        raise Refused(f"{' and '.join(SETTINGS.values())} in {file} are repositories like owner/name", "setup", 1)
    return settings


def places(home: Path) -> set[str]:
    """Return the repositories whose issues are cards."""
    settings = read_settings(home / ".config/cards.env")
    return {settings[name].lower() for name in SETTINGS.values()}


def answer(mode: str, started: float, **fields) -> None:
    print(json.dumps({"status": "ok", "summary": "", "artifacts": [], "approval": None, "followups": [], "job_id": None, "session_id": None, "repo": "card",
                      "mode": mode, "cost_usd": None, "duration_ms": round((time.monotonic() - started) * 1000), "stop_reason": None, "card": None} | fields, ensure_ascii=False))


def main() -> int:
    parser = argparse.ArgumentParser(description="File cards as issues and show the open ones to the brain")
    parser.add_argument("--config", type=Path, default=Path.home() / ".config/cards.env", metavar="FILE")
    modes = parser.add_subparsers(dest="mode", required=True)
    modes.add_parser("new", help="file a card of the brain: {key, where, title, body} on standard input")
    modes.add_parser("file", help="file a finding of this machine to the inbox: {key, title, body} on standard input")
    comment = modes.add_parser("comment", help="comment on a card, text on standard input")
    comment.add_argument("where")
    comment.add_argument("number")
    modes.add_parser("publish", help="send the open cards to the brain").add_argument("--print", action="store_true", help="print them instead")
    options = parser.parse_args()
    os.umask(0o077)
    started, home = time.monotonic(), Path.home()
    try:
        settings = read_settings(options.config)
        tracker, store = Tracker(settings), Store(Path(settings.get("CARDS_STATE") or home / ".local/state/cards"))
        if options.mode == "publish":
            if options.print:
                print(json.dumps(json.loads(fit(snapshot(tracker, cutter(home)))), indent=1, ensure_ascii=False))
                return 0
            if not (command := shlex.split(settings.get("CARDS_SEND", ""))):
                raise Refused(f"{options.config} has no CARDS_SEND", "setup", 1)
            return publish(tracker, store, command, home)
        raw = sys.stdin.buffer.read(2 * MAX_BYTES + 1)
        with store.locked():
            if options.mode == "comment":
                done = comment_card(tracker, store, options.where, options.number, raw)
            else:
                done = file_card(tracker, store, options.mode, (from_brain if options.mode == "new" else from_program)(raw))
                settle(tracker, store)
        answer(options.mode, started, **done)
        return 0
    except Refused as refused:
        status, summary, reason, code = "blocked", str(refused), refused.reason, refused.code
    except (Stop, subprocess.SubprocessError, *BROKEN) as error:
        what = error.summary if isinstance(error, Stop) else str(error) if type(error) is RuntimeError else type(error).__name__
        status, summary, reason, code = "failed", f"{what}; the same request can be sent again", "error", 1
    print(f"cards: {summary}", file=sys.stderr)
    if options.mode != "publish":
        answer(options.mode, started, status=status, summary=summary, stop_reason=reason)
    return code


if __name__ == "__main__":
    sys.exit(main())
