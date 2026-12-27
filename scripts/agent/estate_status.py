#!/usr/bin/env python3
"""Tell the board how builds, pull requests, deploys, logins and spending stand. See docs/board.md.

It starts no worker and costs nothing. Everything goes out as one JSON object on the standard input of
STATUS_SEND; the texts in it come from builds and logs, so they are cleaned here and only ever shown there.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path

import cards
from build_change import Config, Stop
from progress import Cleaner
from reconcile import QUIET_SECONDS, Deploys, Forgejo, GitHub, NoAnswer, Reconciler, delivered, settled
from usage import DAY, spend, started

JOB = re.compile(r"[0-9]{8}T[0-9]{6}Z-[0-9a-f]{6}")
ENDED = {"done", "blocked", "failed", "stopped"}
PASS_SECONDS = 12
MAX_STATUS = 256 * 1024 - 1024
# Workers on this machine that the router can have at once; the third slot is the operator's.
READERS = 2
SHOWN_DAYS = 14


def load(file: Path, otherwise: object) -> object:
    try:
        found = json.loads(file.read_text())
    except (OSError, ValueError, RecursionError):
        return otherwise
    return found if isinstance(found, type(otherwise)) else otherwise


def save(file: Path, content: object) -> None:
    new = file.with_name(f"{file.name}.new")
    new.write_text(json.dumps(content, ensure_ascii=False) + "\n")
    new.replace(file)


def held(folder: Path, pattern: str, proc: Path = Path("/proc")) -> int:
    """How many of these lock files are held; trying to take one could turn a real request away.

    A container's /proc/locks leaves out a lock whose taker has ended, as `flock` has; the open file still shows it.
    """
    files = {str(file.resolve()) for file in folder.glob(pattern)}
    taken = set()
    for link in proc.glob("[0-9]*/fd/*"):
        try:
            name = os.readlink(link)
            if name in files and "FLOCK" in (link.parent.parent / "fdinfo" / link.name).read_text():
                taken.add(name)
        except OSError:
            continue
    return len(taken)


def builds(jobs: Path, now: float) -> list[dict]:
    """The builds that run, and those that ended within a day; the newest first."""
    found = []
    for folder in sorted(jobs.iterdir(), reverse=True) if jobs.is_dir() else []:
        if not JOB.fullmatch(folder.name) or now - started(folder.name) > 2 * DAY:
            continue
        state = load(folder / "progress.json", {})
        if state.get("job") != folder.name or now - (state.get("updated_at") or 0) > DAY:
            continue
        # Whoever wrote it may have been killed.
        if state.get("phase") not in ENDED and (folder / "result.json").exists():
            state["phase"] = "failed"
        found.append(state)
    return found[:20]


def shown(entry: dict, clean: Cleaner) -> dict:
    """What the board gets of a pull request."""
    result = {name: entry.get(name) for name in ("card", "url", "repo", "jobs", "state", "ci", "ci_url", "deploy")}
    result["ci_excerpt"] = "\n".join(clean(line, 300) for line in str(entry.get("ci_excerpt") or "").split("\n"))[:3000]
    result["deploy_note"] = clean(entry.get("deploy_note"), 400)
    if isinstance(review := entry.get("review"), dict):
        result["review"] = {"risk": review.get("risk"), "summary": clean(review.get("summary"), 2000), "findings": [
            {**{name: finding.get(name) for name in ("priority", "kind", "line")}, "file": clean(finding.get("file"), 200), "text": clean(finding.get("text"), 1000)}
            for finding in (review.get("findings") or [])[:10] if isinstance(finding, dict)]}
    if isinstance(pictures := entry.get("pictures"), list):
        result["pictures"] = pictures[:12]
    return result


def fit(status: dict) -> bytes:
    """The status as bytes that the gate takes; what is long and can be read elsewhere goes first."""
    for shorten in (lambda: None,
                    lambda: [entry.update(diff=str(entry.get("diff"))[:8000]) for entry in status["infra"]],
                    lambda: [entry.update(diff="", prompt="") for entry in status["infra"]],
                    lambda: [entry.update(ci_excerpt="", review=None) for entry in status["pulls"]],
                    lambda: status.update(pulls=status["pulls"][:10], jobs=status["jobs"][:5])):
        shorten()
        raw = json.dumps(status, ensure_ascii=False).encode()
        if len(raw) <= MAX_STATUS:
            break
    return raw


class Estate:
    def __init__(self, settings: dict[str, str], config: Config, home: Path):
        self.jobs = home / ".local/state/agent-dispatch/jobs"
        self.locks = home / ".local/state/agent-dispatch/locks"
        self.state = Path(settings.get("STATUS_STATE") or home / ".local/state/estate-status")
        self.state.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.previews = home / ".local/state/infra-preview/entries.json"
        self.send_command = shlex.split(settings.get("STATUS_SEND", ""))
        self.clean = config.cleaner
        self.slots = 1
        builder = home / ".config/agent-dispatch/builder.env"
        if builder.exists() and (match := re.search(r"^BUILDER_JOBS=([1-9])\s*$", builder.read_text(), re.MULTILINE)):
            self.slots = int(match[1])
        projects = home / "projects"
        forgejo = None
        if settings.get("STATUS_FORGEJO_TOKEN"):
            forgejo = Forgejo(config.forgejo_url, settings["STATUS_FORGEJO_TOKEN"], settings.get("STATUS_FORGEJO_USER", ""), self.clean)
        self.card_command = shlex.split(settings.get("CARD_COMMAND", ""))
        self.forgejo, self.issue_repos = forgejo, settings.get("STATUS_FORGEJO_REPOS", "").split()
        if any(Path(word).name == "cards.py" for word in self.card_command):
            # An issue there is a card already. Without the settings no card is filed at all.
            with contextlib.suppress(cards.Refused):
                known = cards.places(home)
                self.issue_repos = [name for name in self.issue_repos if name.lower() not in known]
        self.reconciler = lambda: Reconciler(projects, GitHub(self.clean), forgejo, Deploys(projects, home / ".local/state/merge-deploy/status.json", self.clean))

    def pulls(self, now: float) -> list[dict]:
        oldest = time.strftime("%Y%m%d", time.gmtime(now - 60 * DAY))
        file = self.state / "pulls.json"
        known = self.reconciler().all(delivered(self.jobs, oldest), load(file, {}), now)
        save(file, known)
        # A settled one stays for a while, because the board closes its card only then.
        fresh = [entry for entry in known.values() if entry.get("state") and (
            now - entry.get("since", now) < SHOWN_DAYS * DAY or entry["state"] != "closed" and not settled(entry))]
        return [shown(entry, self.clean) for entry in sorted(fresh, key=lambda entry: entry["jobs"][-1], reverse=True)[:50]]

    def inbox(self, now: float) -> None:
        """One card in Triage for each issue that a workflow opened; the board knows the key, so a repeated one makes none."""
        file = self.state / "issues.json"
        known = load(file, {})
        if not self.forgejo or not self.card_command or now - known.get("asked_at", 0) < QUIET_SECONDS:
            return
        for name in self.issue_repos:
            try:
                issues = self.forgejo.issues(name)
            except (NoAnswer, KeyError, TypeError, ValueError) as error:
                print(f"estate-status: issues of {name}: {type(error).__name__}", file=sys.stderr)
                continue
            for issue in issues:
                key = f"issue:{name.rpartition('/')[2].lower()}:{issue['number']}"
                if key not in known and self.card(key, issue["title"], f"A workflow opened this issue.\n\n{issue['url']}"):
                    known[key] = int(now)
        save(file, known | {"asked_at": now})

    def card(self, key: str, title: str, body: str) -> bool:
        card = {"key": key, "title": title.lstrip("- ")[:120] or key, "body": body[:7000]}
        try:
            return not subprocess.run(self.card_command, input=json.dumps(card).encode(), capture_output=True, timeout=90).returncode
        except (OSError, subprocess.SubprocessError):
            return False

    def spend(self, now: float) -> dict:
        file = self.state / "usage.json"
        panel, used = spend(self.jobs, load(file, {}), now)
        save(file, used)
        return panel

    def look(self, now: float) -> dict:
        login = load(self.state / "login.json", {})
        expires = login.get("expires_at") if isinstance(login.get("expires_at"), int) else None
        return {"v": 1, "at": int(now), "login": {"expires_at": expires, "days_left": max(0, int((expires - now) // DAY)) if expires else None},
                "slots": {"build": [held(self.locks, "builder-[0-9]"), self.slots], "read": [min(held(self.locks, "slot-[0-9]"), READERS), READERS]},
                "jobs": builds(self.jobs, now), "pulls": self.pulls(now), "infra": load(self.previews, [])[:20], "spend": self.spend(now)}

    def send(self, status: dict) -> bool:
        try:
            done = subprocess.run(self.send_command, input=fit(status), capture_output=True, timeout=60)
        except (OSError, subprocess.SubprocessError) as error:
            print(f"estate-status: not sent: {type(error).__name__}", file=sys.stderr)
            return False
        if done.returncode:
            print(f"estate-status: not sent: {self.clean(done.stderr.decode(errors='replace'), 300)}", file=sys.stderr)
        return not done.returncode


def main() -> int:
    parser = argparse.ArgumentParser(description="Send the state of the estate to the board")
    parser.add_argument("--watch", type=int, default=0, metavar="SECONDS", help="stay this long while a build runs")
    parser.add_argument("--print", action="store_true", help="print it instead of sending it")
    options = parser.parse_args()
    os.umask(0o077)
    home = Path.home()
    try:
        estate = Estate(dict(os.environ), Config.load(home / ".config/agent-dispatch"), home)
    except Stop as stop:
        print(f"estate-status: {stop.summary}", file=sys.stderr)
        return 1
    if not estate.send_command and not options.print:
        print("estate-status: STATUS_SEND is not set", file=sys.stderr)
        return 1
    until, sent = time.monotonic() + options.watch, True
    while True:
        status = estate.look(time.time())
        if options.print:
            print(json.dumps(status, indent=1, ensure_ascii=False))
        else:
            sent = estate.send(status)
            estate.inbox(time.time())
        if time.monotonic() >= until or all(job.get("phase") in ENDED for job in status["jobs"]):
            return 0 if sent else 1
        time.sleep(PASS_SECONDS)


if __name__ == "__main__":
    sys.exit(main())
