#!/usr/bin/env python3
"""After a merge, run Ansible's dry run for what changed and put the difference on the board. See docs/board.md.

It applies nothing and starts no model. The only thing it runs is `make baseline` with APPLY=0, always at the head
of origin/main and never at anything unmerged. What Ansible prints is cleaned here and only ever shown.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from fnmatch import fnmatchcase
from itertools import pairwise
from pathlib import Path

from build_change import Config, Phone, Stop
from progress import Cleaner

MAIN = "refs/remotes/origin/main"
MAP = "scripts/agent/preview-map.json"
HOUR, DAY = 3600, 24 * 3600
# After a merge somebody often applies it soon, so the first looks come close together.
QUICK, QUICK_FOR = 20 * 60, 3 * HOUR
NOTICE_FOR = 14 * DAY
# The timer starts the next pass, so that systemd never has to end one.
PASS_FOR = 2 * HOUR
FAILURES = 12
ENTRIES = 20
MAX_DIFF = 32 * 1024
MAX_OUTPUT = 16 * 1024 * 1024
GRACE = 15

NAMES = r"[a-z][a-z0-9_]*(?:,[a-z][a-z0-9_]*)*"
BY_HAND = re.compile(rf"[a-z]+(?: (?!APPLY=)[A-Z_]+={NAMES})*")
COMMIT = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
PULL = re.compile(r"\(#([0-9]{1,9})\)\s*$|^Merge pull request #([0-9]{1,9})\b")
HEADING = re.compile(r"(TASK|RUNNING HANDLER|PLAY) \[|PLAY RECAP \*")
RECAP = re.compile(r"(\S+)\s+: ok=[0-9]+\s+changed=([0-9]+)\s+unreachable=([0-9]+)\s+failed=([0-9]+)")
# This inventory has no host of the group, so the merge changes nothing here. A difference that holds the words has a sign in front.
NO_HOSTS = re.compile(r"^(?:\[ERROR\]: |ERROR! ).*leaves us with no hosts to target", re.MULTILINE)
KEY_BEGIN, KEY_END = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY"), re.compile(r"-----END [A-Z ]*PRIVATE KEY")
# A value that looks random, behind a name that says it is secret.
SECRET = re.compile(r"((?:passw(?:or)?d|passphrase|secret|token|credential|api_?key|private_?key)[\w.-]*[\"']?\s*[:=]\s*[\"']?)"
                    r"(?=[A-Za-z+/_=.-]*[0-9])[A-Za-z0-9+/_=.-]{8,}(?=[\"',;]*$)", re.IGNORECASE)
# What Ansible needs to reach the hosts and 1Password. Nothing else gets through, so no variable can set an option of make or Ansible.
KEPT = {"HOME", "LANG", "LC_ALL", "LOGNAME", "PATH", "SHELL", "SSH_AUTH_SOCK", "TMPDIR", "TZ", "USER", "XDG_CONFIG_HOME", "XDG_RUNTIME_DIR"}


class Fault(Exception):
    """Nothing can be previewed for now."""


@dataclass(frozen=True)
class Scope:
    """What one dry run covers, or the command of a playbook that is left to a person."""

    tags: str = ""
    limit: str = ""
    by_hand: str = ""

    def __post_init__(self):
        if not all(isinstance(value, str) and (not value or re.fullmatch(NAMES, value)) for value in (self.tags, self.limit)):
            raise ValueError("tags and limit are names with commas")
        if not isinstance(self.by_hand, str) or self.by_hand and (self.tags or self.limit or not BY_HAND.fullmatch(self.by_hand)):
            raise ValueError("by_hand is a target of make with its variables")

    def baseline(self) -> list[str]:
        if self.by_hand:
            raise ValueError("this is left to a person")
        return ["make", "baseline", *(f"{name}={value}" for name, value in (("TAGS", self.tags), ("LIMIT", self.limit)) if value)]

    def dry_run(self) -> list[str]:
        return [*self.baseline(), "APPLY=0"]

    def first(self) -> str:
        """The dry run as a person types it."""
        return f"make {self.by_hand}" if self.by_hand else " ".join(self.baseline())

    def shown(self) -> tuple[str, str]:
        """Tags and limit as the board shows them."""
        if self.by_hand:
            named = re.search(r"TAGS=(\S+)", self.by_hand)
            return named[1] if named else self.by_hand.split()[0], ""
        return self.tags, self.limit


EVERYTHING = Scope()


@dataclass
class Entry:
    """The merges behind a scope, and what its last dry run said."""

    commit: str
    pulls: list[int]
    state: str = "queued"
    diff: str = ""
    since: float = 0
    ran_at: float = 0

    def __post_init__(self):
        if (not isinstance(self.commit, str) or not COMMIT.fullmatch(self.commit) or not isinstance(self.diff, str)
                or not isinstance(self.pulls, list) or not all(type(number) is int for number in self.pulls)
                or self.state not in ("queued", "clean", "pending", "failed", "by hand")
                or not all(type(moment) in (int, float) for moment in (self.since, self.ran_at))):
            raise ValueError("not an entry")

    @property
    def open(self) -> bool:
        return self.state != "clean"


@dataclass(frozen=True)
class Merge:
    commit: str
    pulls: list[int]
    paths: list[str]


def rules(raw: str) -> Callable[[str], list[Scope]]:
    """What to run for a path: the first rule with a pattern that fits it, in which `*` also stands for folders."""
    known = []
    for rule in json.loads(raw)["rules"]:
        if not isinstance(rule["paths"], list):
            raise TypeError("paths is a list")
        known.append((rule["paths"], [Scope(by_hand=rule["by_hand"])] if "by_hand" in rule else [Scope(run["tags"], run["limit"]) for run in rule["runs"]]))
    return lambda path: next((scopes for patterns, scopes in known if any(fnmatchcase(path, pattern) for pattern in patterns)), [EVERYTHING])


class Checkout:
    """A clone that only this script uses, because it throws away local changes."""

    def __init__(self, path: Path):
        self.path = path

    def git(self, *words: str) -> str:
        try:
            done = subprocess.run(["git", "-C", str(self.path), "-c", "core.hooksPath=/dev/null", *words], capture_output=True, text=True,
                                  errors="surrogateescape", timeout=300, env=os.environ | {"GIT_TERMINAL_PROMPT": "0"})
        except (OSError, subprocess.SubprocessError) as error:
            raise Fault(f"git {words[0]}: {type(error).__name__}") from error
        if done.returncode:
            raise Fault(f"git {words[0]}: {done.stderr.strip()[-300:]}")
        return done.stdout

    def fetch(self) -> str:
        # Git looks for a repository in the folders above, and a worktree or a branch is somebody's work.
        if not (self.path / ".git").is_dir() or (self.path / ".git/HEAD").read_text().startswith("ref:"):
            raise Fault(f"{self.path} has to be a clone of its own with a detached HEAD")
        self.git("fetch", "--quiet", "--no-tags", "origin", f"+refs/heads/main:{MAIN}")
        return self.commit(MAIN)

    def commit(self, name: str) -> str:
        return self.git("rev-parse", "--verify", f"{name}^{{commit}}").strip()

    def merges(self, older: str, newer: str) -> list[Merge] | None:
        """What came to main in between, oldest first; none if main was rewritten."""
        try:
            self.git("merge-base", "--is-ancestor", older, newer)
        except Fault:
            return None
        found = []
        for line in self.git("log", "--first-parent", "--reverse", "--format=%H %s", f"{older}..{newer}").split("\n")[:-1]:
            commit, _, subject = line.partition(" ")
            pull = PULL.search(subject)
            # Without renames, so that the old place of a file counts as well.
            paths = self.git("diff", "--name-only", "-z", "--no-renames", f"{commit}^", commit).split("\0")[:-1]
            found.append(Merge(commit, [int(pull[1] or pull[2])] if pull else [], paths))
        return found

    def place(self, commit: str) -> None:
        """Put exactly the head of main into the checkout; ignored files such as the inventory stay."""
        self.git("reset", "--quiet", "--hard", commit)
        if not self.commit("HEAD") == self.commit(MAIN) == commit:
            raise Fault(f"{self.path} is not at the head of main")
        if left := self.git("status", "--porcelain").splitlines():
            raise Fault(f"{self.path} has {len(left)} file(s) that are not on main, first {left[0][3:]}")


def environment() -> dict[str, str]:
    kept = {name: value for name, value in os.environ.items() if name in KEPT or name.startswith("OP_")}
    return {"LANG": "C.UTF-8"} | kept | {"ANSIBLE_NOCOLOR": "1", "ANSIBLE_CHECK_MODE_MARKERS": "0"}


def run_make(command: list[str], folder: Path, seconds: float) -> tuple[int | None, str]:
    """The exit code, or none if time ran out, and the end of what it wrote."""
    # A file, because an SSH connection that stays open for the next task would keep a pipe open as well.
    with tempfile.TemporaryFile() as output:
        try:
            process = subprocess.Popen(command, cwd=folder, env=environment(), stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT, start_new_session=True)
        except OSError as error:
            return 127, f"{command[0]}: {type(error).__name__}"
        try:
            code = process.wait(seconds)
        except BaseException as error:
            end(process)
            if not isinstance(error, subprocess.TimeoutExpired):
                raise
            code = None
        output.seek(max(0, output.seek(0, os.SEEK_END) - MAX_OUTPUT))
        return code, output.read().decode(errors="replace")


def end(process: subprocess.Popen) -> None:
    """End the whole process group; what is left of it after the first signal gets the second."""
    for signum in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(process.pid, signum)
            process.wait(GRACE)
        except (ProcessLookupError, subprocess.TimeoutExpired):
            pass


# What Ansible printed


def tidy(lines: list[str], clean: Cleaner, room: int) -> str:
    """These lines for the screen in about this many bytes. The last one always stays, because it names the host."""
    kept, inside = [], False
    for number, line in enumerate(lines):
        if inside or KEY_BEGIN.search(line):
            if not inside:
                kept.append("[removed]")
            inside = not KEY_END.search(line)
            continue
        # The indentation is most of what a difference in YAML says, and the cleaner folds spaces.
        mark, indent, rest = re.match(r"([-+ ]?)([ \t]*)(.*)", line, re.DOTALL).groups()
        text = mark + indent.expandtabs(4)[:80] + SECRET.sub(r"\1[removed]", clean(rest, 400))
        size = len(text.encode()) + 1
        if size > room and number < len(lines) - 1:
            kept += [f"… {len(lines) - number - 1} more lines", tidy(lines[-1:], clean, room)]
            break
        room -= size
        kept.append(text)
    return "\n".join(kept)


def read(code: int | None, output: str, clean: Cleaner, minutes: float) -> tuple[str, str]:
    """The state and the text of a dry run: the hosts first, then the tasks that failed, then those that would change something."""
    blocks: list[list[str]] = [[]]
    for line in output.split("\n"):
        if HEADING.match(line):
            blocks.append([])
        blocks[-1].append(line.rstrip(" *") if not blocks[-1] else line)
    ended = blocks[-1][0].startswith("PLAY RECAP")
    hosts = [match.groups() for line in blocks[-1] if (match := RECAP.match(line))] if ended else []
    if not ended and code and NO_HOSTS.search(output):
        return "clean", ""
    if not ended or code != 0:
        state = "failed"
    elif any(int(changed) for _, changed, _, _ in hosts):
        state = "pending"
    else:
        return "clean", ""

    failed, changed = [], []
    for block in blocks:
        lines = [line for line in block if line.strip() and not line.startswith(("ok: [", "skipping: [", "included: ", "[WARNING]", "[DEPRECATION"))]
        if any(line.startswith(("fatal: [", "failed: [")) and after != "...ignoring" for line, after in pairwise([*lines, ""])):
            failed.append(lines)
        elif any(line.startswith("changed: [") for line in lines):
            changed.append(lines)
    if state == "failed" and not failed:
        failed.append([line for line in output.split("\n") if line.strip()][-30:])
    head = [f"The dry run was ended after {minutes:g} minutes. The last it wrote of was {blocks[-1][0] or 'nothing'}"] if code is None else []
    for host, changes, away, broken in hosts:
        head.append(f"{host}: {changes} changed" + (f", {broken} failed" if broken != "0" else "") + (", unreachable" if away != "0" else ""))
    parts = [tidy(head, clean, 4000)] if head else []
    left = MAX_DIFF - 200 - sum(len(part.encode()) for part in parts)
    tasks = failed + changed
    share = max(1000, left // len(tasks)) if tasks else 0
    for number, task in enumerate(tasks):
        text = tidy(task, clean, share - 500)
        left -= len(text.encode()) + 2
        if left < 0:
            parts.append(f"… {len(tasks) - number} more tasks")
            break
        parts.append(text)
    return state, "\n\n".join(parts)


# The state


def write(file: Path, content: object) -> None:
    new = file.with_name(f"{file.name}.new")
    new.unlink(missing_ok=True)
    with open(os.open(new, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as opened:
        json.dump(content, opened, ensure_ascii=False)
    new.replace(file)


def told(entry: Entry, scope: Scope) -> dict:
    """The entry as the board takes it. Nothing that Ansible or a commit says gets into the command or the prompt."""
    command = prompt = ""
    if entry.open:
        numbers = [f"#{number}" for number in entry.pulls]
        cause = f"In homelab-infra, {'pull request ' + ', '.join(numbers) if numbers else 'commit ' + entry.commit[:8]} is merged"
        first = scope.first()
        command = first
        if entry.state == "pending":
            command = f"{first} APPLY=1"
            verify = f"make verify TAGS={scope.tags}" if scope.tags else "make verify"
            prompt = (f"{cause}, and the dry run `{first}` shows changes. Run it again on the newest main and tell me what it would change and whether "
                      f"that is what the merge meant. After my yes run `{command}`, then `{verify}`, and record the change in the notes.")
        elif entry.state == "failed":
            prompt = f"{cause}, and the dry run `{first}` failed. Run it again on the newest main, find the cause and propose a fix. Apply nothing."
        else:
            prompt = (f"{cause}, and it changed files of `{first}`, which is only run by hand. Read the change and tell me what has to be done. "
                      "Start with the dry run, and change a host only after my yes to the exact command with APPLY=1.")
    tags, limit = scope.shown()
    return {"commit": entry.commit, "tags": tags, "limit": limit, "state": entry.state, "diff": entry.diff, "command": command, "prompt": prompt}


class Preview:
    def __init__(self, checkout: Checkout, folder: Path, clean: Cleaner, phone: Phone, minutes: float = 25, runs: int = 24, hours: float = 6,
                 make: Callable[[list[str], Path, float], tuple[int | None, str]] = run_make, clock: Callable[[], float] = time.time):
        self.checkout, self.folder, self.clean, self.phone = checkout, folder, clean, phone
        self.minutes, self.most, self.recheck, self.make, self.clock = minutes, runs, hours * HOUR, make, clock
        self.seen: str | None = None
        self.queue: dict[Scope, Entry] = {}
        self.entries: dict[Scope, Entry] = {}
        self.runs: list[float] = []
        self.failures = 0
        # Whether the state was lost, so that nobody knows what was open.
        self.lost = False
        self.load()

    def load(self) -> None:
        file = self.folder / "state.json"
        try:
            raw = json.loads(file.read_text())
            queue, entries = ({Scope(**each["scope"]): Entry(**each["entry"]) for each in raw[name]} for name in ("queue", "entries"))
            runs, failures, seen, lost = [float(moment) for moment in raw["runs"]], int(raw["failures"]), raw["seen"], raw["lost"] is True
            if seen is not None and not COMMIT.fullmatch(seen) or any(scope.by_hand for scope in queue):
                raise ValueError("not a state")
        except FileNotFoundError:
            return
        except (KeyError, TypeError, ValueError, RecursionError) as error:
            print(f"infra-preview: the state is damaged and starts anew: {type(error).__name__}", file=sys.stderr)
            file.replace(file.with_name("state.damaged"))
            self.lost = True
            return
        self.seen, self.queue, self.entries, self.runs, self.failures, self.lost = seen, queue, entries, runs, failures, lost

    def save(self) -> None:
        def listed(entries: dict[Scope, Entry]) -> list[dict]:
            return [{"scope": asdict(scope), "entry": asdict(entry)} for scope, entry in entries.items()]

        write(self.folder / "state.json", {"v": 1, "seen": self.seen, "queue": listed(self.queue), "entries": listed(self.entries), "runs": self.runs,
                                           "failures": self.failures, "lost": self.lost})
        newest = sorted(self.entries.items(), key=lambda item: (item[1].open, item[1].since), reverse=True)
        write(self.folder / "entries.json", [told(entry, scope) for scope, entry in newest[:ENTRIES]])

    def paused(self) -> bool:
        return (self.folder / "pause").exists()

    def step(self) -> bool:
        """Take in what was merged and make at most one dry run; whether there was one."""
        if self.paused():
            print("infra-preview: paused")
            return False
        head, now = self.checkout.fetch(), self.clock()
        if self.seen is None:
            if self.lost:
                self.queue[EVERYTHING] = Entry(head, [])
        elif self.seen != head:
            self.take(head, now)
        self.seen, self.lost, self.failures = head, False, 0
        self.entries = {scope: entry for scope, entry in self.entries.items() if not self.over(entry, now)}
        self.runs = [moment for moment in self.runs if now - DAY < moment <= now]
        scope = self.next(now)
        self.save()
        if scope is None:
            return False
        self.checkout.place(head)
        # Counted before it starts, so that one which is cut off each time stays within the cap too.
        self.runs.append(now)
        self.save()
        code, output = self.make(scope.dry_run(), self.checkout.path, self.minutes * 60)
        self.record(scope, *read(code, output, self.clean, self.minutes))
        self.save()
        return True

    def take(self, head: str, now: float) -> None:
        merges = self.checkout.merges(self.seen, head)
        if merges is None:
            self.queue[EVERYTHING] = Entry(head, [])
            return
        try:
            wanted = rules(self.checkout.git("show", f"{head}:{MAP}"))
        except (Fault, KeyError, TypeError, ValueError) as error:
            print(f"infra-preview: {MAP} cannot be used, so everything is looked at: {type(error).__name__}", file=sys.stderr)
            wanted = rules('{"rules": []}')
        for merge in merges:
            found: dict[Scope, list[str]] = {}
            for path in merge.paths:
                for scope in wanted(path):
                    found.setdefault(scope, []).append(path)
            for scope, paths in found.items():
                if scope.by_hand:
                    pulls = joined(self.entries.get(scope), merge.pulls)
                    self.entries[scope] = Entry(merge.commit, pulls, "by hand", tidy(paths, self.clean, 4000), now, now)
                    self.tell(scope, self.entries[scope])
                else:
                    self.queue[scope] = Entry(merge.commit, joined(self.queue.get(scope), merge.pulls))

    def over(self, entry: Entry, now: float) -> bool:
        return now - entry.ran_at > {"clean": DAY, "by hand": NOTICE_FOR}.get(entry.state, float("inf"))

    def next(self, now: float) -> Scope | None:
        """What to run now: first what was merged, then what is open and may have been applied by hand since."""
        if self.queue:
            if len(self.runs) < self.most:
                return next(iter(self.queue))
            print(f"infra-preview: {len(self.queue)} scope(s) wait, because {self.most} dry runs were made within a day")
            return None
        due = [(entry.ran_at, scope) for scope, entry in self.entries.items() if entry.state in ("pending", "failed")
               and now - entry.ran_at >= (min(QUICK, self.recheck) if entry.state == "pending" and now - entry.since < QUICK_FOR else self.recheck)]
        # A quarter is kept for merges.
        return min(due, key=lambda item: item[0])[1] if due and len(self.runs) < self.most * 3 // 4 else None

    def record(self, scope: Scope, state: str, diff: str) -> None:
        now, job, old = self.clock(), self.queue.pop(scope, None), self.entries.get(scope)
        cause = job or old
        pulls = joined(old if old and old.open else None, cause.pulls)
        since = now if job or old.state != state else old.since
        self.entries[scope] = entry = Entry(cause.commit, pulls, state, diff, since, now)
        print(f"infra-preview: {scope.first()} at {self.seen[:12]}: {state}")
        if entry.open and (job or (old.state, state) == ("failed", "pending")):
            self.tell(scope, entry)

    def tell(self, scope: Scope, entry: Entry) -> None:
        title = {"pending": "A merge waits to be applied", "failed": "The dry run of a merge failed", "by hand": "A merge is to be applied by hand"}[entry.state]
        numbers = ", ".join(f"#{number}" for number in entry.pulls)
        self.phone.push(title, f"homelab-infra {numbers or entry.commit[:8]}: {scope.first()}", None, 4 if entry.state == "failed" else 3, "mag")

    def fail(self) -> None:
        self.failures += 1
        self.save()
        if self.failures == FAILURES:
            self.phone.push("Dry runs after a merge do not work", f"{FAILURES} passes in a row failed. See journalctl --user -u infra-preview.", None, 4, "warning")


def joined(old: Entry | None, pulls: list[int]) -> list[int]:
    return list(dict.fromkeys([*(old.pulls if old else []), *pulls]))[-10:]


def number(name: str, default: float, most: float) -> float:
    value = os.environ.get(f"INFRA_PREVIEW_{name}") or default
    try:
        if 0 < float(value) <= most:
            return float(value)
    except ValueError:
        pass
    raise Fault(f"INFRA_PREVIEW_{name} has to be a number up to {most:g}")


def main() -> int:
    home = Path.home()
    checkout, folder, ntfy = (Path(os.environ.get(f"INFRA_PREVIEW_{name}") or default).expanduser() for name, default in (
        ("CHECKOUT", home / "infra-preview/homelab-infra"), ("STATE", home / ".local/state/infra-preview"), ("NTFY_FILE", "/dev/null")))
    # Ending this script ends the dry run as well.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (folder / "lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("infra-preview: another run is active")
            return 0
        try:
            clean = Config.load(home / ".config/agent-dispatch").cleaner
            preview = Preview(Checkout(checkout), folder, clean, Phone.load(ntfy), number("MINUTES", 25, 60), int(number("RUNS", 24, 100)), number("HOURS", 6, 168))
        except (Fault, Stop) as error:
            print(f"infra-preview: {error}", file=sys.stderr)
            return 1
        until = time.monotonic() + PASS_FOR
        try:
            while preview.step() and time.monotonic() < until:
                pass
        except Fault as error:
            print(f"infra-preview: {clean(str(error), 500)}", file=sys.stderr)
            preview.fail()
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
