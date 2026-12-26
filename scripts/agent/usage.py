"""What the jobs cost at list price and how much of their input came from the cache. See docs/board.md."""

from __future__ import annotations

import json
import re
import time
from datetime import UTC, datetime
from pathlib import Path

JOB = re.compile(r"[0-9]{8}T[0-9]{6}Z-[0-9a-f]{6}")
DAY = 86400
MODES = {"change": "builds", "read": "questions", "analyze": "house questions", "research": "web research", "diagnose": "alerts", "outline": "captures"}


def started(job: str) -> float:
    return datetime.strptime(job[:16], "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC).timestamp()


def amount(value: object) -> float:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value < 1e12 else 0.0


def tokens(folder: Path) -> list[int]:
    """The input of a job in tokens: all of it, and what came from the cache."""
    total = cached = 0
    for log in [folder / "worker.log", folder / "stream.jsonl", *folder.glob("fix/worker.log")]:
        try:
            with log.open(errors="replace") as lines:
                ends = [line for line in lines if '"type":"result"' in line]
        except OSError:
            continue
        for line in ends:
            try:
                used = json.loads(line)["usage"]
                parts = [int(amount(used.get(name))) for name in ("cache_read_input_tokens", "cache_creation_input_tokens", "input_tokens")]
            except (ValueError, KeyError, TypeError, AttributeError):
                continue
            total, cached = total + sum(parts), cached + parts[0]
    return [total, cached]


def spend(jobs: Path, known: dict[str, list], now: float) -> tuple[dict, dict[str, list]]:
    """The panel, and what each finished job of the last 30 days used, so that no log is read twice."""
    used = {}
    for folder in sorted(jobs.iterdir()) if jobs.is_dir() else []:
        if not JOB.fullmatch(folder.name) or now - started(folder.name) > 30 * DAY:
            continue
        if folder.name in known:
            used[folder.name] = known[folder.name]
            continue
        try:
            result = json.loads((folder / "result.json").read_text())
            cost, mode = amount(result.get("cost_usd")), str(result.get("mode"))
        except (OSError, ValueError, AttributeError):
            continue
        used[folder.name] = [cost, mode, *tokens(folder)]
    midnight = datetime.fromtimestamp(now).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    since = {"day": midnight, "week": now - 7 * DAY, "month": now - 30 * DAY}
    panel: dict = {name: round(sum(entry[0] for job, entry in used.items() if started(job) >= start), 2) for name, start in since.items()}
    kinds: dict[str, float] = {}
    for cost, mode, _, _ in used.values():
        kind = MODES.get(mode, "other")
        kinds[kind] = kinds.get(kind, 0) + cost
    total, cached = (sum(entry[place] for entry in used.values()) for place in (2, 3))
    panel["cache_hit"] = round(cached / total, 3) if total else None
    panel["by_kind"] = {kind: round(cost, 2) for kind, cost in sorted(kinds.items(), key=lambda item: -item[1]) if cost}
    return panel, used


if __name__ == "__main__":
    print(json.dumps(spend(Path.home() / ".local/state/agent-dispatch/jobs", {}, time.time())[0], indent=1))
