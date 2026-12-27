"""Forgejo's API for what acts on a label of the owner. See docs/merge-deploy.md and docs/card-dispatch.md."""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.parse
import urllib.request

PAGE = 50


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect would carry the token to another address."""

    def redirect_request(self, *_args):
        return None


OPENER = urllib.request.build_opener(NoRedirect)


class Incomplete(Exception):
    """An entry of a timeline is missing or cannot be read."""


class Forgejo:
    """One repository, only to read."""

    def __init__(self, url: str, repo: str, token: str):
        self.base, self.token = f"{url.rstrip('/')}/api/v1/repos/{repo}/", token

    def answer(self, path: str, request: urllib.request.Request) -> bytes:
        try:
            with OPENER.open(request, timeout=30) as response:
                return response.read()
        except urllib.error.HTTPError as error:
            error.close()
            raise RuntimeError(f"Forgejo answered {error.code} to {path or 'the repository'}") from error

    def get(self, path: str, **query):
        """Return the decoded answer; every path asked for has to exist, and an empty one is the repository itself."""
        headers = {"Authorization": f"token {self.token}", "Accept": "application/json"}
        place = f"{self.base}{path}".rstrip("/")
        return json.loads(self.answer(path, urllib.request.Request(f"{place}?{urllib.parse.urlencode(query)}", headers=headers)))

    def pages(self, path: str, key: str | None = None, **query) -> list[dict]:
        """Read until an empty page, because the server may cap the page size below the one asked for."""
        found: list[dict] = []
        for page in range(1, 1001):
            answer = self.get(path, **query, limit=PAGE, page=page)
            items = answer[key] if key else answer
            if not items:
                return found
            found += items
        raise RuntimeError(f"Forgejo has no end of {path}")


class Sender(Forgejo):
    """The same repository, with the few changes that SENDS lists."""

    SENDS: tuple[tuple[str, str, set[str]], ...] = ()

    def send(self, method: str, path: str, **content):
        if not any(method == known and re.fullmatch(place, path) and content.keys() == fields for known, place, fields in self.SENDS):
            raise ValueError(f"this client does not send {', '.join(sorted(content)) or 'that'} with {method} {path}")
        headers = {"Authorization": f"token {self.token}", "Accept": "application/json", "Content-Type": "application/json"}
        data = json.dumps(content).encode() if content else None
        answer = self.answer(path, urllib.request.Request(f"{self.base}{path}", data=data, headers=headers, method=method))
        return json.loads(answer) if answer else None


class Filer(Sender):
    """What files cards: a new issue and a comment, and nothing that changes an issue that exists."""

    SENDS = (
        ("POST", "issues", {"title", "body"}),
        ("POST", r"issues/[1-9]\d*/comments", {"body"}),
    )

    def new(self, title: str, body: str) -> dict:
        return self.send("POST", "issues", title=title, body=body)

    def comment(self, number: int, text: str) -> None:
        self.send("POST", f"issues/{number}/comments", body=text)


class Cards(Sender):
    """What a program may do to an issue: comment, label, close and reopen, and never change what it says."""

    SENDS = (
        ("POST", r"issues/[1-9]\d*/comments", {"body"}),
        ("POST", r"issues/[1-9]\d*/labels", {"labels"}),
        ("DELETE", r"issues/[1-9]\d*/labels/[1-9]\d*", set()),
        ("PATCH", r"issues/[1-9]\d*", {"state"}),
    )

    def comment(self, number: int, text: str) -> None:
        self.send("POST", f"issues/{number}/comments", body=text)

    def add_label(self, number: int, label: int) -> list[dict]:
        """Return the labels that the issue has then."""
        return self.send("POST", f"issues/{number}/labels", labels=[label])

    def remove_label(self, number: int, label: int) -> None:
        self.send("DELETE", f"issues/{number}/labels/{label}")

    def close(self, number: int) -> None:
        self.send("PATCH", f"issues/{number}", state="closed")

    def reopen(self, number: int) -> None:
        self.send("PATCH", f"issues/{number}", state="open")


def read_timeline(forgejo, number: int) -> list[dict]:
    """Return every entry of an issue or pull request in order, or refuse when one is missing or cannot be read."""
    path = f"issues/{number}/timeline"
    # Entries that the token may not see can leave a page empty in the middle, and without a page number none is missing.
    paged, whole = forgejo.pages(path), forgejo.get(path) or []
    try:
        events = {event["id"]: event for event in whole if event["id"] + 0 and event["type"] + ""}
        complete = len(events) == len(whole) and events.keys() >= {event["id"] for event in paged}
    except (TypeError, KeyError):
        complete = False
    if not complete:
        raise Incomplete(f"the timeline of {number} was not read completely")
    return [events[key] for key in sorted(events)]


def login(user: dict | None) -> str:
    return (user or {}).get("login") or "nobody"
