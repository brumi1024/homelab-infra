#!/usr/bin/env python3
"""Deploy merged pull requests that the owner labelled. See docs/merge-deploy.md."""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

BRANCH = "main"
LABEL = "auto-deploy"
WORKFLOW = "validate.yml"
RUNNING = ("unknown", "waiting", "running", "blocked")
# Seconds between two starts of the timer, between two passes while something ends by itself, and until the last such pass.
INTERVAL = 5 * 60
POLL = 30
POLL_FOR = 20 * 60
# Intervals until a merge that only has to wait gets a message.
PATIENCE = 12
HACTL_TIMEOUT = 45 * 60
SETUP_TIMEOUT = 20 * 60
TERM_GRACE = 30
ALERT_AFTER_FAILURES = 6
ALERT_AGAIN = 6 * 3600
MESSAGE_BYTES = 4000
PAGE = 50
EXIT_BUSY = 75
NO_COMMIT = "0" * 40

STATES = {"nothing": (0,), "ready": (0,), "done": (0,), "refused": (3, EXIT_BUSY), "failed": (1,)}
SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
INSTANCE = re.compile(r"[a-z0-9_-]+")

# Timeline types of Forgejo 17 that leave what a merge brings alone; any other one, also one of a later version, counts as a change.
HARMLESS = frozenset((
    "comment", "reopen", "close", "issue_ref", "commit_ref", "comment_ref", "pull_ref", "label", "milestone", "assignees", "change_title",
    "start_tracking", "stop_tracking", "add_time_manual", "cancel_tracking", "delete_time_manual", "added_deadline", "modified_deadline",
    "removed_deadline", "add_dependency", "remove_dependency", "code", "review", "lock", "unlock", "review_request", "dismiss_review",
    "project", "project_board", "pull_scheduled_merge", "pull_cancel_scheduled_merge", "pin", "unpin",
))
AGAIN = "so remove the label and add it again"

# Direct pushes that change nothing else hold no merge back.
INERT, NOT_INERT = ("docs/", "state/"), ("docs/dependencies.md",)
PLAIN = ("100644", "100755")

# What a later program reads, the state that needs a person most first.
SHOWN = ("failed", "by hand", "running", "waiting", "none", "done")
SHOWN_ITEMS = 20
SHOWN_TEXT = 300

# What `make setup` installs from.
SETUP = (".python-version", "package.json", "package-lock.json", "pyproject.toml", "uv.lock")


class Held(Exception):
    """Something is in the way for now; `loud` if waiting alone will not clear it, `soon` if it ends by itself within minutes."""

    def __init__(self, reason: str, loud: bool = False, soon: bool = False):
        super().__init__(sentence(reason))
        self.loud, self.soon = loud, soon


class Stop(Exception):
    """Something went wrong that a person has to look at before the next deploy."""


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect would carry the token to another address."""

    def redirect_request(self, *_args):
        return None


OPENER = urllib.request.build_opener(NoRedirect)


class Forgejo:
    def __init__(self, url: str, repo: str, token: str):
        self.base, self.token = f"{url.rstrip('/')}/api/v1/repos/{repo}/", token

    def get(self, path: str, **query):
        """Return the decoded answer; every path asked for has to exist."""
        headers = {"Authorization": f"token {self.token}", "Accept": "application/json"}
        request = urllib.request.Request(f"{self.base}{path}?{urllib.parse.urlencode(query)}", headers=headers)
        try:
            with OPENER.open(request, timeout=30) as response:
                return json.loads(response.read())
        except urllib.error.HTTPError as error:
            error.close()
            raise RuntimeError(f"Forgejo answered {error.code} to {path}") from error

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


class Checkout:
    def __init__(self, path: Path):
        self.path, self.setup_owed = path, path / ".git/merge-deploy-setup"

    def git(self, *args: str) -> str:
        result = subprocess.run(
            ["git", "-C", str(self.path), "-c", "core.hooksPath=/dev/null", *args],
            capture_output=True, text=True, errors="surrogateescape", timeout=300, env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        )
        if result.returncode:
            raise RuntimeError(f"git {args[0]} failed: {result.stderr.strip()[-300:]}")
        return result.stdout

    def fetch_main(self) -> str:
        self.git("fetch", "--quiet", "--no-tags", "origin", f"+refs/heads/{BRANCH}:refs/remotes/origin/{BRANCH}")
        return self.commit(f"refs/remotes/origin/{BRANCH}")

    def pull_head(self, number: int) -> str:
        """Return the head that the merged pull request had when it was first looked at."""
        ref = f"refs/merge-deploy/{number}"
        if not self.git("for-each-ref", ref):
            self.git("fetch", "--quiet", "--no-tags", "origin", f"+refs/pull/{number}/head:{ref}")
        return self.commit(ref)

    def commit(self, ref: str) -> str:
        return self.git("rev-parse", "--verify", f"{ref}^{{commit}}").strip()

    def history(self, sha: str) -> set[str]:
        return set(self.git("rev-list", sha).split())

    def merges(self, older: str, newer: str) -> list[str]:
        """The commits that brought main from older to newer, oldest first."""
        return self.git("rev-list", "--first-parent", "--reverse", f"{older}..{newer}").split()

    def parents(self, sha: str) -> list[str]:
        return self.git("rev-list", "--parents", "--max-count=1", sha).split()[1:]

    def is_merge_of(self, sha: str, head: str) -> bool:
        """Whether a merge or squash commit holds exactly what Git makes of its first parent and this head."""
        parents = self.parents(sha)
        if not parents or parents[1:] not in ([], [head]):
            return False
        try:
            return self.git("merge-tree", "--write-tree", parents[0], head).split() == self.git("rev-parse", f"{sha}^{{tree}}").split()
        except RuntimeError as error:
            print(error, file=sys.stderr)
            return False

    def is_inert(self, sha: str) -> bool:
        """Whether a commit is no merge and only edits, adds or removes plain files that no host and no check uses."""
        parents = self.parents(sha)
        if len(parents) != 1:
            return False
        # A `.gitmodules` could hide a submodule, and a rename would hide where a file came from.
        fields = self.git("diff-tree", "-r", "-z", "--raw", "--no-renames", "--ignore-submodules=none", parents[0], sha).split("\0")[:-1]
        for change, path in zip(fields[::2], fields[1::2], strict=True):
            old, new = change.lstrip(":").split()[:2]
            plain = new == "100644" if old == "000000" else old in PLAIN and new in (old, "000000")
            if not plain or not path.startswith(INERT) or path in NOT_INERT:
                return False
        return bool(fields)

    def move(self, sha: str) -> None:
        self.require_clean()
        if self.git("diff", "--name-only", "HEAD", sha, "--", *SETUP):
            self.setup_owed.touch()
        self.git("checkout", "--quiet", "--detach", sha)

    def make_ready(self) -> None:
        self.require_clean()
        if self.setup_owed.exists():
            code, output = run_group(["make", "setup"], self.path, SETUP_TIMEOUT)
            print(output)
            if code != 0:
                raise RuntimeError("make setup failed in the deploy checkout")
            self.setup_owed.unlink()
            self.require_clean()

    def require_clean(self) -> None:
        if changes := self.git("status", "--porcelain").splitlines():
            raise Stop(f"The deploy checkout has {len(changes)} local change(s), first `{changes[0].strip()}`. Nothing else may use it.")


def run_group(command: list[str], directory: Path, timeout: float) -> tuple[int, str]:
    """Run without the tokens of this script, and leave nothing behind when it takes too long or this script is stopped."""
    env = {key: value for key, value in os.environ.items() if not key.startswith(("MERGE_DEPLOY_", "NTFY_"))}
    process = subprocess.Popen(command, cwd=directory, env=env, stdout=subprocess.PIPE, text=True, errors="replace", start_new_session=True)
    try:
        output, _ = process.communicate(timeout=timeout)
    except BaseException as error:
        output = end(process)
        if not isinstance(error, subprocess.TimeoutExpired):
            print(output)
            raise
        print(f"{command[0]} was ended after {timeout} seconds", file=sys.stderr)
    return process.returncode, output


def end(process: subprocess.Popen) -> str:
    """End the process group, the hard way if it does not end by itself, and return what it wrote."""
    output = ""
    for signum in (signal.SIGTERM, signal.SIGKILL):
        with contextlib.suppress(OSError):
            os.killpg(process.pid, signum)
        try:
            output, _ = process.communicate(timeout=TERM_GRACE)
        except subprocess.TimeoutExpired as late:
            output = (late.output or b"").decode(errors="replace")
    process.wait()
    return output


def raise_on_signals() -> None:
    def stop(signum, _frame):
        for name in (signal.SIGTERM, signal.SIGHUP):
            signal.signal(name, signal.SIG_IGN)
        raise SystemExit(128 + signum)

    for name in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(name, stop)


def run_hactl(checkout: Path, instance: str, sha: str, since: str, apply: bool) -> tuple[int, str]:
    command = [str(checkout / "hactl"), "deploy", "-i", instance, "--ref", sha, "--since", since, "--unattended"]
    return run_group(command + (["--apply"] if apply else []), checkout, HACTL_TIMEOUT)


def read_result(code: int, output: str, instance: str, sha: str, since: str) -> dict:
    """Return hactl's result, or a failed one if its last line is not exactly what hactl promises."""
    lines = output.strip().splitlines()
    try:
        result = json.loads(lines[-1])
        previous = result["previous"]
        if (
            result["instance"] == instance and result["ref"] == sha and result["since"] == since and code in STATES[result["state"]]
            and (previous == since or result["state"] in ("refused", "failed") and (previous is None or SHA.fullmatch(previous)))
            and all(isinstance(reason, str) for reason in result["reasons"])
            and isinstance(result["pushed"], bool)
        ):
            result["reasons"] = [reason.encode(errors="replace").decode() for reason in result["reasons"]]
            return {**result, "busy": code == EXIT_BUSY,
                    "retry": result["state"] == "refused" and (code == EXIT_BUSY or previous != since)}
    except (IndexError, KeyError, TypeError, ValueError):
        pass
    return {"state": "failed", "previous": None, "pushed": None, "retry": False, "busy": False,
            "reasons": [f"hactl ended with exit code {code} without a usable result"]}


def send_ntfy(title: str, body: str, priority: str) -> None:
    headers = {"Title": title, "Priority": priority, "Tags": "rocket"}
    if token := os.environ.get("NTFY_TOKEN"):
        headers["Authorization"] = f"Bearer {token}"
    data = body.encode(errors="replace")[:MESSAGE_BYTES].decode(errors="ignore").encode()
    call(urllib.request.Request(os.environ["NTFY_URL"], data=data, headers=headers))


def call(request: urllib.request.Request | str) -> None:
    with OPENER.open(request, timeout=20):
        pass


class MergeDeploy:
    def __init__(self, forgejo, checkout: Checkout, owner: str, instances: list[str], state_dir: Path, apply: bool,
                 hactl=run_hactl, notify=send_ntfy):
        self.forgejo, self.checkout, self.owner, self.instances = forgejo, checkout, owner, instances
        self.state_file, self.stop_file, self.apply = state_dir / "state.json", state_dir / "stop", apply
        self.status_file = state_dir / "status.json"
        self.run_hactl, self.send = hactl, notify
        self.pulls: dict[str, dict] = {}
        self.approvals: dict[str, int | Held | None] = {}
        # Whether another pass soon may get further, and whether this one counts towards PATIENCE.
        self.soon, self.counts = False, True
        self.state = {"label_id": None, "labels_after": 0, "host": {}, "merges": {}, "deploying": None, "stopped": False,
                      "outbox": [], "failures": 0, "shown": {}}
        if self.state_file.exists():
            try:
                self.state = {**self.state, **json.loads(self.state_file.read_text())}
            except (ValueError, TypeError):
                if not apply:
                    raise
                damaged = self.state_file.with_suffix(".damaged")
                self.stop_file.write_text(
                    f"The state file was damaged and is now {damaged}. Check with `./hactl status` what each host runs. "
                    "Labels from before the next run do not count any more.\n")
                self.state_file.replace(damaged)

    # State and messages

    def save(self) -> None:
        if self.apply:
            write(self.state_file, self.state)
            try:
                write(self.status_file, self.status())
            except OSError as error:
                print(f"the status could not be written: {error}", file=sys.stderr)

    def status(self) -> dict:
        """What became of the merges that carry the label, for a program; the newest news first."""
        items = []
        for sha, item in self.state["shown"].items():
            known = {name: item["instances"][name] for name in self.instances if name in item["instances"]}
            if known:
                worst = min(known, key=lambda name: SHOWN.index(known[name]["state"]))
                note = known[worst]["note"]
                items.append({"pull": item["pull"], "url": item["url"], "merge": sha, "state": known[worst]["state"],
                              "instances": {name: entry["state"] for name, entry in known.items()},
                              "note": clean(f"{worst}: {note}" if note and len(known) > 1 else note),
                              "at": max(entry["at"] for entry in known.values())})
        items.sort(key=lambda item: (item["at"], item["pull"]), reverse=True)
        return {"v": 1, "at": int(time.time()), "items": items[:SHOWN_ITEMS]}

    def show(self, instance: str, merges, state: str, note: object = "") -> None:
        """Note for the status what became of these merges, as far as they are of pull requests with the label."""
        for sha in merges:
            if sha in self.pulls or sha in self.state["shown"]:
                pull = self.pulls.get(sha) or {}
                item = self.state["shown"].setdefault(
                    sha, {"pull": int(pull.get("number", 0)), "url": clean(pull.get("html_url") or ""), "instances": {}})
                entry = item["instances"].get(instance, {})
                if (entry.get("state"), entry.get("note")) != (state, clean(note)):
                    item["instances"][instance] = {"state": state, "note": clean(note), "at": int(time.time())}

    def turn(self, before: tuple[str, ...], state: str, note: str, only=lambda sha: True) -> None:
        """Show another state for whatever is in one of these."""
        for sha, item in self.state["shown"].items():
            for instance, entry in item["instances"].items():
                if entry["state"] in before and only(sha):
                    self.show(instance, [sha], state, note)

    def notify(self, title: str, body: str, priority: str = "4") -> None:
        print(f"notify: {title}: {body}")
        if self.apply:
            self.state["outbox"].append([title, body, priority])
            self.save()
            self.flush()

    def flush(self) -> None:
        """Send what is waiting; a message that is not accepted stays and holds up no other."""
        for message in self.state["outbox"][:] if self.apply else []:
            try:
                self.send(*message)
            except Exception as error:
                print(f"ntfy failed, kept for the next run: {error}", file=sys.stderr)
                continue
            self.state["outbox"].remove(message)
            self.save()

    def merge(self, instance: str, sha: str) -> dict:
        """What is known of one merge on one instance, kept for good: the owner's label event it is done with, and what was said."""
        return self.state["merges"].setdefault(f"{instance} {sha}", {"label": 0, "held": 0, "said": []})

    def finish(self, instance: str, labels: dict[str, int]) -> None:
        """Be done with these merges until the owner labels one of them again."""
        for sha, label in labels.items():
            self.merge(instance, sha).update(label=label, held=0)
        self.save()

    def hold(self, instance: str, merges: list[str], held: Held) -> None:
        print(f"{instance}: held back: {held}")
        self.soon |= held.soon
        self.show(instance, merges, "by hand" if held.loud else "waiting", held)
        if not held.loud and not self.counts:
            return
        if held.loud:
            said = self.merge(instance, merges[-1])["said"]
            news = [] if str(held) in said else merges[-1:]
            said += [str(held)] * len(news)
        else:
            for sha in merges:
                self.merge(instance, sha)["held"] += 1
            news = [sha for sha in merges if self.merge(instance, sha)["held"] == PATIENCE]
        if news:
            self.notify(f"{instance}: {short(news)} not deployed yet", f"{held} Every run tries again.")

    # One pass

    def run(self) -> None:
        self.soon = False
        self.turn(("running",), "failed", "The run that deployed it was interrupted.")
        self.flush()
        if self.stopped():
            return
        try:
            self.look()
        except Stop as error:
            print(f"stop: {error}")
            if self.apply:
                self.stop_file.write_text(f"{error}\n", errors="replace")
                self.state["deploying"] = None
                self.stopped()
        self.save()

    def stopped(self) -> bool:
        stopped = self.stop_file.exists()
        if stopped and not self.state["stopped"]:
            reason = self.stop_file.read_text(errors="replace").strip() or "The stop file was made by hand."
            self.state["stopped"] = True
            self.notify("Automatic deploys are stopped", f"{reason}\nRemove {self.stop_file} to start them again.", "5")
        self.state["stopped"] = stopped
        if stopped:
            self.turn(("waiting",), "by hand", "Automatic deploys are stopped.")
        return stopped

    def look(self) -> None:
        if deploying := self.state["deploying"]:
            raise Stop(self.failure(**deploying, pushed=None, reasons=["the pass that ran it was interrupted"]))
        head = self.read_forgejo()
        for instance in self.instances:
            self.advance(instance, head)

    def read_forgejo(self) -> str:
        """Read the head of the protected main and the merged pull requests that carry the label."""
        if self.forgejo.get(f"branches/{BRANCH}")["protected"] is not True:
            raise Stop(f"{BRANCH} is not protected, so its commits prove nothing.")
        self.pulls, self.approvals = {}, {}
        ids = [label["id"] for label in self.forgejo.pages("labels") if label["name"] == LABEL]
        known = self.state["label_id"]
        if len(ids) > 1 or known and ids != [known]:
            self.state["label_id"] = None
            raise Stop(f"The repository has {len(ids)} labels named {LABEL}, or another one than before. Once there is one and deploys "
                       "run again, it counts only where you add it after that.")
        if ids:
            for pull in self.forgejo.pages("pulls", state="closed", sort="oldest", labels=ids[0]):
                if pull["merged"] is True and pull["base"]["ref"] == BRANCH and ids[0] in [label["id"] for label in pull["labels"]]:
                    self.pulls[pull["merge_commit_sha"]] = pull
            if not known:
                self.adopt(ids[0])
        self.turn(("waiting", "by hand"), "none", "It has no label any more.", only=lambda sha: sha not in self.pulls)
        return self.checkout.fetch_main()

    def adopt(self, label: int) -> None:
        """Take a label that is not known yet; a writer can rename labels, so where it already is says nothing."""
        # A trial keeps no state, so every trial would be the first run and no label would ever count.
        # An open one counts too, because a label from before its merge can approve it.
        pulls = self.forgejo.pages("pulls", state="all", sort="oldest", labels=label) if self.apply else []
        events = [event["id"] for pull in pulls for event in self.timeline(pull["number"])]
        self.state.update(label_id=label, labels_after=max([self.state["labels_after"], *events]))
        print(f"label {LABEL} is new here and counts after event {self.state['labels_after']}")

    def advance(self, instance: str, head: str) -> None:
        """Deploy the head to one instance if a labelled merge waits for it and nothing is in the way."""
        history = self.checkout.history(head)
        host = self.state["host"].get(instance)
        problem = None
        if host in history:
            self.show_done(instance, host)
            _, merges, problem = self.examine(instance, host, head)
        else:
            merges = ["any merge"] if self.pulls.keys() & history else []
        if not merges:
            return
        try:
            if host in history and not problem:
                try:
                    self.require_check(head)
                except Held as held:
                    # Only a check that still runs spares the host a question; a person may have deployed over a failed one.
                    if held.soon:
                        raise
            trusted = self.checkout.commit("HEAD")
            if trusted not in history:
                raise Stop(f"The deploy checkout is at {trusted[:12]}, which is not part of {BRANCH}.")
            # hactl names the host's commit when it refuses a wrong one, before it builds or runs anything.
            result = self.hactl(instance, trusted, NO_COMMIT)
            since = result["previous"]
            if since not in history:
                raise Held(f"the host runs {since[:12]}, which is not part of {BRANCH}" if since else
                           f"hactl cannot tell what the host runs: {sentences(result['reasons'])}", soon=result["busy"])
            self.state["host"][instance] = since
            self.show_done(instance, since)
            labels, merges, problem = self.examine(instance, since, head)
            if merges:
                self.deploy(instance, since, head, labels, merges, problem)
        except Held as held:
            self.hold(instance, merges, held)

    def show_done(self, instance: str, host: str) -> None:
        shown = self.state["shown"]
        self.show(instance, [sha for sha in self.pulls.keys() & self.checkout.history(host)
                             if shown.get(sha, {"instances": {}})["instances"].get(instance, {}).get("state") != "done"], "done")

    # Approval

    def examine(self, instance: str, since: str, head: str) -> tuple[dict[str, int], list[str], Held | None]:
        """Return the owner's label events after `since`, the merges to act on or speak of, and what is in the way."""
        labels, problems = {}, {}
        commits = self.checkout.merges(since, head)
        if self.pulls.keys().isdisjoint(commits):
            return labels, [], None
        for sha in commits:
            if sha not in self.approvals:
                try:
                    self.approvals[sha] = self.approval(sha)
                except Held as held:
                    self.approvals[sha] = held
            found = self.approvals[sha]
            if isinstance(found, Held):
                problems[sha] = found
                self.show(instance, [sha], "by hand" if found.loud else "waiting", found)
            elif found is not None:
                labels[sha] = found
        if merges := [sha for sha, label in labels.items() if label > self.merge(instance, sha)["label"]]:
            return labels, merges, next(iter(problems.values()), None)
        for sha, held in problems.items():
            if held.loud and str(held) not in self.merge(instance, sha)["said"]:
                return labels, [sha], held
        return labels, [], None

    def approval(self, sha: str) -> int | None:
        """Return the id of the label event with which the owner approved this merge, or None for a commit that needs no approval."""
        pull = self.pulls.get(sha)
        if pull is None:
            if self.checkout.is_inert(sha):
                return None
            raise Held(f"commit {sha[:12]} is not deployed, and it is a direct push or has no label {LABEL}")
        number = int(pull["number"])
        name = f"pull request {number} ({sha[:12]})"
        events = self.timeline(number)
        merged = [event for event in events if event["type"] == "merge_pull"]
        labels = [e for e in events if e["type"] == "label" and (e["label"] or {}).get("id") == self.state["label_id"]]
        if not labels or labels[-1]["body"] != "1":
            raise Held(f"{name} is not deployed and has no label {LABEL}")
        label = labels[-1]
        if login(label["user"]) != self.owner:
            raise Held(f"the label on {name} was added by {login(label['user'])}, so remove it and add it yourself", loud=True)
        if label["id"] <= self.state["labels_after"]:
            raise Held(f"the label on {name} was added before this script knew the label, {AGAIN}", loud=True)
        if len(merged) != 1:
            raise Held(f"the timeline of {name} was not read completely, because it names {len(merged)} merges", loud=True)
        if login(pull["merged_by"]) != self.owner:
            raise Held(f"{name} was merged by {login(pull['merged_by'])}", loud=True)
        try:
            pushes = [list(json.loads(e["body"])["commit_ids"] or []) for e in events if e["type"] == "pull_push"]
            pushed = [commit for commits in pushes for commit in commits]
        except (ValueError, TypeError, KeyError):
            raise Held(f"the pushes to {name} cannot be read", loud=True) from None
        if sha in pushed or sha == self.checkout.pull_head(number):
            raise Held(f"{name} was merged without a commit of its own, so it can carry unlabelled commits along", loud=True)
        if label["id"] < merged[0]["id"]:
            self.require_unchanged(name, number, sha, events, label, merged[0], pushes)
        return label["id"]

    def require_unchanged(self, name: str, number: int, sha: str, events: list[dict], label: dict, merged: dict, pushes: list[list]) -> None:
        """Want proof that the merge brought exactly what the pull request held when it was labelled."""
        try:
            labelled = when(label["created_at"])
            for event in events:
                harmless = event["type"] in HARMLESS or event["type"] == "delete_branch" and event["id"] > merged["id"]
                if harmless or event is merged:
                    continue
                if event["id"] > label["id"]:
                    raise Held(f"{name} was changed after its label ({clean(event['type'])}), {AGAIN}", loud=True)
                if when(event["created_at"]) >= labelled:
                    raise Held(f"{name} was changed in the same second as its label ({clean(event['type'])}), {AGAIN}", loud=True)
            # Forgejo takes a push to a closed pull request along when it is reopened, without an entry for the push.
            reopened = [when(event["created_at"]) for event in events if event["type"] == "reopen" and event["id"] < label["id"]]
            runs = [run for run in self.forgejo.pages("actions/runs", key="workflow_runs", ref=f"refs/pull/{number}/head",
                                                      event="pull_request", workflow_id=WORKFLOW)
                    if (run["event"], run["workflow_id"], run["prettyref"]) == ("pull_request", WORKFLOW, f"#{number}")
                    and when(run["created"]) < labelled]
            seen = max(runs, key=lambda run: run["id"], default=None)
            if seen and any(when(seen["created"]) <= at for at in reopened):
                seen = None
        except (ValueError, TypeError, KeyError):
            raise Held(f"the times in the timeline or the checks of {name} cannot be read, {AGAIN}", loud=True) from None
        if not seen:
            raise Held(f"no check shows which commit {name} ended with when it was labelled, {AGAIN}", loud=True)
        head = self.checkout.pull_head(number)
        if seen["commit_sha"] != head or pushes and pushes[-1][-1:] != [head]:
            raise Held(f"{name} was merged with another last commit than it had when it was labelled, {AGAIN}", loud=True)
        if not self.checkout.is_merge_of(sha, head):
            raise Held(f"{name} was merged in a way that does not show that it is what was labelled, {AGAIN}", loud=True)

    def timeline(self, number: int) -> list[dict]:
        """Return every entry in order, or refuse when one is missing or cannot be read."""
        path = f"issues/{number}/timeline"
        # Entries that the token may not see can leave a page empty in the middle, and without a page number none is missing.
        paged, whole = self.forgejo.pages(path), self.forgejo.get(path) or []
        try:
            events = {event["id"]: event for event in whole if event["id"] + 0 and event["type"] + ""}
            complete = len(events) == len(whole) and events.keys() >= {event["id"] for event in paged}
        except (TypeError, KeyError):
            complete = False
        if not complete:
            raise Held(f"the timeline of pull request {number} was not read completely", loud=True)
        return [events[key] for key in sorted(events)]

    def require_check(self, sha: str) -> None:
        """Want the newest run of the workflow for this push to main green; a commit status could come from any workflow."""
        runs = [run for run in self.forgejo.pages("actions/runs", key="workflow_runs", head_sha=sha, event="push", workflow_id=WORKFLOW)
                if (run["commit_sha"], run["event"], run["workflow_id"], run["prettyref"]) == (sha, "push", WORKFLOW, BRANCH)]
        status = max(runs, key=lambda run: run["id"])["status"] if runs else "waiting"
        if status in RUNNING:
            raise Held(f"the check of {sha[:12]} has not finished", soon=True)
        if status != "success":
            raise Held(f"the check of {sha[:12]} ended as {status}", loud=True)

    # Deploying

    def hactl(self, instance: str, sha: str, since: str, apply: bool = False) -> dict:
        self.checkout.make_ready()
        code, output = self.run_hactl(self.checkout.path, instance, sha, since, apply)
        print(output)
        return read_result(code, output, instance, sha, since)

    def deploy(self, instance: str, since: str, sha: str, labels: dict[str, int], merges: list[str], problem: Held | None) -> None:
        if problem:
            raise problem
        self.require_check(sha)
        # The host runs this commit already, and hactl refuses a change that brings other tools than the checkout's.
        self.checkout.move(since)
        self.show(instance, merges, "waiting", "hactl looks at the change.")
        self.save()
        before: dict[str, dict] = {}
        result = self.hactl(instance, sha, since)
        if result["state"] == "ready":
            if self.read_forgejo() != sha or self.stop_file.exists():
                print(f"{instance}: something changed during the preview, waiting for the next pass")
                self.soon = True
                return
            labels, _, problem = self.examine(instance, since, sha)
            if problem:
                raise problem
            self.require_check(sha)
            if not self.apply:
                print(f"{instance}: would deploy {sha[:12]} over {since[:12]}")
                return
            # Done with before it starts, so that a deploy that fails or is interrupted is not repeated.
            before = {commit: dict(self.merge(instance, commit)) for commit in labels}
            self.state["deploying"] = {"instance": instance, "sha": sha, "since": since}
            self.show(instance, labels, "running")
            self.finish(instance, labels)
            result = self.hactl(instance, sha, since, apply=True)
        elif result["state"] == "failed":
            result["pushed"] = False

        if result["state"] == "failed":
            self.show(instance, labels, "failed", sentences(result["reasons"]))
            raise Stop(self.failure(instance, sha, since, result["pushed"], result["reasons"]))
        self.state["deploying"] = None
        if result["retry"]:
            for commit, merge in before.items():
                self.merge(instance, commit).update(merge)
            held = Held(sentences(result["reasons"]), soon=result["busy"])
            self.show(instance, before, "waiting", held)
            raise held
        self.show(instance, labels, *{
            "done": ("done",), "nothing": ("done", "It changes no file on the host."),
        }.get(result["state"], ("by hand", f"Deploy it by hand. {sentences(result['reasons'])}")))
        self.finish(instance, labels)
        later = f"Until a person deploys, the host still records {since[:12]} and every later merge carries this one along"
        if result["state"] == "done":
            self.state["host"][instance] = sha
            self.notify(f"{instance} deployed", f"{sha[:12]} is live. Before it was {since[:12]}.", "3")
        elif result["state"] == "nothing":
            self.notify(f"{instance}: {short(merges)} changes no file on the host",
                        f"{later}. If it changed tools or checks, every later merge is refused.", "2")
        else:
            self.notify(f"{instance}: {short(merges)} is not deployed", f"Deploy it by hand. {later}. {sentences(result['reasons'])}")

    def failure(self, instance: str, sha: str, since: str, pushed: bool | None, reasons: list[str]) -> str:
        files = {True: "Files may already be on the host.", False: "Nothing was pushed."}.get(
            pushed, "It is not known whether files reached the host.")
        return (f"To go back: ./hactl deploy -i {instance} --ref {since} --rollback --apply\n"
                f"The deploy of {sha[:12]} to {instance} failed. {files}\n{sentences(reasons)[:2000]}")


def short(commits: list[str]) -> str:
    return ", ".join(sha[:12] for sha in commits[-5:])


def sentences(texts: list[str]) -> str:
    return " ".join(sentence(text) for text in texts)


def when(text: str) -> datetime:
    found = datetime.fromisoformat(text)
    if found.tzinfo is None:
        raise ValueError("a time without a zone")
    return found


def clean(text: object) -> str:
    """Return one short line without control, formatting or broken characters."""
    kept = "".join(" " if char.isspace() else char for char in str(text) if char.isspace() or unicodedata.category(char)[0] != "C")
    return " ".join(kept.split())[:SHOWN_TEXT]


def write(path: Path, content: dict) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(content, indent=2))
    temporary.replace(path)


def login(user: dict | None) -> str:
    return (user or {}).get("login") or "nobody"


def sentence(text: object) -> str:
    words = str(text).strip()
    return words[:1].upper() + words[1:] + ("" if words.endswith((".", "!", "?")) else ".")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="deploy; without it only preview and report")
    args = parser.parse_args()

    needed = ["FORGEJO_URL", "REPO", "TOKEN", "OWNER", "INSTANCES", "CHECKOUT"] + (["HEARTBEAT_URL"] if args.apply else [])
    settings = {name: os.environ.get(f"MERGE_DEPLOY_{name}", "").strip() for name in needed}
    if missing := [f"MERGE_DEPLOY_{name}" for name, value in settings.items() if not value]:
        parser.error(f"set {', '.join(missing)}")
    if args.apply and not os.environ.get("NTFY_URL"):
        parser.error("--apply needs NTFY_URL")
    instances = settings["INSTANCES"].split()
    if not all(INSTANCE.fullmatch(name) for name in instances):
        parser.error("MERGE_DEPLOY_INSTANCES holds instance names, separated by spaces")

    raise_on_signals()
    try:
        code = locked_pass(settings, instances, args.apply)
    except Exception as error:
        print(f"run failed: {type(error).__name__}: {error}", file=sys.stderr)
        if args.apply:
            alert(f"The state could not be read or written, so nothing is deployed: {type(error).__name__}: {error}")
        return 1
    if code == 0 and args.apply:
        try:
            call(settings["HEARTBEAT_URL"])
        except Exception as error:
            print(f"the heartbeat failed: {type(error).__name__}", file=sys.stderr)
    return code or 0


def alert(body: str) -> None:
    """Send a message without the state directory, and note that where a full disk does not matter."""
    marker = Path(os.environ.get("XDG_RUNTIME_DIR") or tempfile.gettempdir()) / "merge-deploy-alert"
    try:
        if time.time() - marker.stat().st_mtime < ALERT_AGAIN:
            return
    except OSError:
        pass
    send_ntfy("Automatic deploys are not working", body, "5")
    marker.touch()


def locked_pass(settings: dict, instances: list[str], apply: bool) -> int | None:
    """Run until nothing is about to end by itself, and return the exit code, or None if another run is active."""
    state_dir = Path(os.environ.get("MERGE_DEPLOY_STATE_DIR", Path.home() / ".local/state/merge-deploy"))
    state_dir.mkdir(parents=True, exist_ok=True)
    with open(state_dir / "lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("another run is active")
            return None
        forgejo = Forgejo(settings["FORGEJO_URL"], settings["REPO"], settings["TOKEN"])
        checkout = Checkout(Path(settings["CHECKOUT"]))
        return poll(MergeDeploy(forgejo, checkout, settings["OWNER"], instances, state_dir, apply))


def poll(job: MergeDeploy) -> int:
    """Repeat the pass while a check or another deploy that a labelled merge waits for still runs, for a limited time."""
    start = time.monotonic()
    number = 0
    while True:
        job.counts = number * POLL % INTERVAL == 0
        code = one_pass(job)
        if code or not job.apply or not job.soon or time.monotonic() - start + POLL > POLL_FOR:
            return code
        number += 1
        time.sleep(POLL)


def one_pass(job: MergeDeploy) -> int:
    try:
        job.run()
    except Exception as error:
        print(f"run failed: {type(error).__name__}: {error}", file=sys.stderr)
        job.state["failures"] += 1
        job.save()
        if job.state["failures"] == ALERT_AFTER_FAILURES:
            job.notify("Automatic deploys are not working", f"{ALERT_AFTER_FAILURES} runs in a row failed. Last error: {error}")
        return 1
    job.state["failures"] = 0
    job.save()
    # No heartbeat while a message could not be delivered.
    return 1 if job.state["outbox"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
