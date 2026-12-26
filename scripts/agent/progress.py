"""How far a build is, as the board shows it. See docs/builder.md.

Everything a builder says about itself is untrusted: it is checked, cleaned and cut here, and only ever shown.
"""

from __future__ import annotations

import json
import math
import re
import time
import urllib.request
from collections.abc import Callable, Iterable
from datetime import datetime
from pathlib import Path


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect would carry the token of a request to another address."""

    def redirect_request(self, *_args):
        return None


OPENER = urllib.request.build_opener(NoRedirect)

PHASES = ("queued", "setup", "build", "checks", "review", "fix", "publish", "done", "blocked", "failed", "stopped")
# What the builder may say of itself; every other phase is set on this side.
OWN_PHASES = ("setup", "build")
LANES = ("plan", "api")
ACTIONS = 12
MAX_LINES = 200
MAX_LOG = 14_000
ANSI = re.compile(r"\x1b(\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(\x07|\x1b\\)?|.)")


class Cleaner:
    """Text for a screen: no control or invisible characters, and no secret or private detail."""

    def __init__(self, patterns: Iterable[str]):
        self.patterns = [re.compile(pattern, re.IGNORECASE) for pattern in patterns]

    def __call__(self, value: object, limit: int) -> str:
        if not isinstance(value, str):
            return ""
        # Cut twice: once so that a long text costs no time, once because a replacement may be longer.
        text = ANSI.sub("", value[:limit * 4 + 400])
        text = " ".join("".join(c if c.isprintable() else " " if c.isspace() else "" for c in text).split())
        for pattern in self.patterns:
            text = pattern.sub("[removed]", text)
        return text[:limit]


def number(value: object, most: float) -> float:
    return min(max(value, 0), most) if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) else 0


def moment(value: object) -> int:
    try:
        return int(datetime.fromisoformat(str(value)).timestamp())
    except (ValueError, OverflowError):
        return 0


def price(tokens: object, prices: tuple[float, ...]) -> float | None:
    """What the tokens cost at list price, for the time before the agent tells it."""
    if not isinstance(tokens, dict) or len(prices) != 4:
        return None
    return sum(number(tokens.get(name), 1e10) * each for name, each in zip(("input", "output", "read", "write"), prices, strict=True)) / 1e6


class Progress:
    """The state of one build, written as a whole file every time so that a reader never sees half of it."""

    def __init__(self, job_dir: Path, clean: Cleaner, prices: tuple[float, ...] = (), max_turns: int = 0,
                 on_lane: Callable[[str, str], None] = lambda before, after: None, **fields: str):
        self.path, self.clean, self.prices, self.on_lane = job_dir / "progress.json", clean, prices, on_lane
        self.started, self.before = time.monotonic(), 0.0
        self.state = {"v": 1, "job": job_dir.name, "card": None, "repo": None, "phase": "queued", "lane": None, "turn": 0,
                      "max_turns": max_turns, "elapsed_s": 0, "cost_usd": None, "commits": 0, "current_tool": None,
                      "recent_actions": [], "last_note": ""} | fields
        self.write()

    def write(self, **fields: object) -> None:
        self.state |= fields
        self.state |= {"elapsed_s": round(time.monotonic() - self.started), "updated_at": int(time.time())}
        new = self.path.with_suffix(".new")
        new.write_text(json.dumps(self.state, ensure_ascii=False) + "\n")
        new.replace(self.path)

    def spent(self, cost: float | None) -> None:
        """A pass is over, so what the next one costs comes on top."""
        self.before += cost or 0
        self.write(cost_usd=round(self.before, 2), current_tool=None)

    def heard(self, told: object, fixing: bool = False) -> None:
        """Take over what the builder said, field by field."""
        if not isinstance(told, dict):
            self.write()
            return
        phase = told.get("phase") if told.get("phase") in OWN_PHASES else self.state["phase"]
        lane = told.get("lane") if told.get("lane") in LANES else self.state["lane"]
        cost = told.get("spent") if isinstance(told.get("spent"), (int, float)) else price(told.get("tokens"), self.prices)
        actions = []
        for entry in (told["actions"] if isinstance(told.get("actions"), list) else [])[-ACTIONS:]:
            if isinstance(entry, dict):
                actions.append({"at": moment(entry.get("at")), "tool": self.clean(entry.get("tool"), 40), "what": self.clean(entry.get("what"), 120)})
        before = self.state["lane"]
        self.write(phase="fix" if fixing else phase, lane=lane, turn=int(number(told.get("turn"), 100_000)),
                   commits=int(number(told.get("commits"), 1000)), recent_actions=actions,
                   cost_usd=None if cost is None else round(self.before + number(cost, 1000), 2),
                   current_tool=actions[-1]["tool"] if actions else None,
                   last_note=self.clean(told.get("note"), 280) or self.state["last_note"])
        if before and lane != before:
            self.on_lane(before, lane)


def log_lines(raw: bytes, clean: Cleaner) -> list[str]:
    """A log as short lines: what the agent wrote and which tools it used, and never what those answered."""
    lines = []
    for line in raw.decode(errors="replace").split("\n"):
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):
            # The first line is often half an event; the log of the setup is plain text.
            if line.strip() and not line.lstrip().startswith("{") and '":' not in line:
                lines.append(clean(line, 300))
            continue
        message = event.get("message") if isinstance(event, dict) else None
        content = message.get("content") if isinstance(message, dict) else None
        for block in content if isinstance(content, list) else []:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "text" and event.get("type") == "assistant":
                lines.append(clean(block.get("text"), 600))
            elif block.get("type") == "tool_use":
                given = block.get("input") if isinstance(block.get("input"), dict) else {}
                what = given.get("description") or given.get("command") or given.get("file_path") or given.get("pattern")
                lines.append(f"> {clean(block.get('name'), 40)} {clean(what, 200)}".rstrip())
            elif block.get("type") == "tool_result" and block.get("is_error") is True:
                lines.append("  failed")
    lines = [line for line in lines if line][-MAX_LINES:]
    while len(json.dumps(lines).encode()) > MAX_LOG:
        lines = lines[max(1, len(lines) // 10):]
    return lines
