"""One question to Claude without any tool, and what its two callers share: board_triage.py and briefing.py. See docs/agent-boxes.md.

What goes in holds text of other people, and what comes out was written by a model that read it: both are data.
"""

from __future__ import annotations

import fcntl
import http.client
import json
import os
import re
import time
import unicodedata
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

API = "https://api.anthropic.com/v1/messages"
API_VERSION = "2026-10-21"
MAX_ANSWER = 256 * 1024
HIDDEN = ("C", "Zl", "Zp")
CARD = re.compile(r"t_[0-9a-f]{4,32}")
# The line that board_dispatch.py builds from; the tests compare them.
REPO = re.compile(r"^\W*Repo\W*:\W*([a-z0-9][a-z0-9-]*)\W*$", re.IGNORECASE | re.MULTILINE)
# Two slashes of either kind start an address without a scheme.
ADDRESS = re.compile(r":/|[/\\]{2}|www\.|mailto:", re.IGNORECASE)


class Failed(Exception):
    """No answer that can be used."""


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """The key goes to one address only, so an answer that points elsewhere is an error."""

    def redirect_request(self, *_):
        return None


OPENER = urllib.request.build_opener(NoRedirect)


def clean(value: object, limit: int, lines: bool = False) -> str:
    """The text without control, reordering and invisible signs, on one line unless told otherwise."""
    if not isinstance(value, str):
        return ""
    text = value[:limit * 2].replace("\r\n", "\n").replace("\r", "\n")
    text = "".join(sign if sign == "\n" or not unicodedata.category(sign).startswith(HIDDEN) else " " if sign in "\t\u2028\u2029" else ""
                   for sign in text)
    return (text.strip() if lines else " ".join(text.split()))[:limit]


def harmless(value: object, limit: int) -> str:
    """A model's text without an address and without a line that would choose where a build happens."""
    text = re.sub(r"\S+", lambda word: "" if ADDRESS.search(word[0]) else word[0], clean(value, limit * 2, lines=True))
    text = re.sub(r"repo(?=\W*:)", "repository", text, flags=re.IGNORECASE)
    return re.sub(r"\n{3,}", "\n\n", text).strip()[:limit].strip()


def write(file: Path, text: str) -> None:
    """The whole file or none of it, for this user only."""
    file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    new = file.with_suffix(".new")
    new.unlink(missing_ok=True)
    with open(os.open(new, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as output:
        output.write(text)
    new.replace(file)


@contextmanager
def locked(file: Path) -> Iterator[None]:
    """Alone with this file, among all processes that ask for it here."""
    file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(os.open(file.with_suffix(".lock"), os.O_WRONLY | os.O_CREAT, 0o600), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


@dataclass(frozen=True)
class Allowance:
    """Calls a local day, counted before each one, so that a failed call counts and a crash repeats none."""

    file: Path
    limit: int

    def used(self) -> int:
        """A file that cannot be read raises, because a count from zero would be no limit, and so does a clock that went back."""
        if not self.file.exists():
            return 0
        count, today = json.loads(self.file.read_text()), time.strftime("%Y-%m-%d")
        if count["day"] > today:
            raise Failed("the calls are counted for a later day than today")
        return int(count["calls"]) if count["day"] == today else 0

    def take(self) -> bool:
        with locked(self.file):
            used = self.used()
            if used >= self.limit:
                return False
            write(self.file, json.dumps({"day": time.strftime("%Y-%m-%d"), "calls": used + 1}) + "\n")
            return True


def api_key(file: Path) -> str:
    """Only this one of the names in the file of Hermes."""
    for line in file.read_text().splitlines():
        name, _, value = line.partition("=")
        if name.strip() == "ANTHROPIC_API_KEY" and (value := value.strip().strip("\"'")):
            return value
    raise Failed("Hermes has no ANTHROPIC_API_KEY")


def ask(key: str, model: str, system: str, content: object, max_tokens: int, seconds: float = 90) -> str:
    """The text of the one answer to the content, which goes in as JSON so that none of it can end its place."""
    question = {"model": model, "max_tokens": max_tokens, "output_config": {"effort": "low"}, "system": system,
                "messages": [{"role": "user", "content": json.dumps(content, ensure_ascii=False)}]}
    request = urllib.request.Request(API, json.dumps(question).encode(), {
        "Content-Type": "application/json", "x-api-key": key, "anthropic-version": API_VERSION})
    try:
        with OPENER.open(request, timeout=seconds) as response:
            answer = json.loads(response.read(MAX_ANSWER))
        if answer["stop_reason"] != "end_turn":
            raise Failed(f"the answer ended with {clean(answer['stop_reason'], 40)}")
        text = "".join(block["text"] for block in answer["content"] if block["type"] == "text").strip()
    except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError) as error:
        # Not its text, which can repeat what was sent.
        raise Failed(f"no answer from the API: {type(error).__name__} {getattr(error, 'code', '')}".strip()) from None
    if not text:
        raise Failed("the answer is empty")
    return text
