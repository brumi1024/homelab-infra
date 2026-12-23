#!/usr/bin/env python3
"""Have the isolated builder make one change, check what comes back, and open the pull request. See docs/builder.md.

The builder runs code nobody has read, so all it returns is untrusted: a patch, a JSON answer and pictures.
Only the tree that the patch produces is used; the commit, its author and the pull request are made here.
"""

from __future__ import annotations

import argparse
import base64
import io
import json
import math
import os
import re
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO

BUSY = 75
POLL_SECONDS = 20
MAX_WAIT = 3 * 3600
MAX_LOST_POLLS = 30
FETCH_ATTEMPTS = 5
KEEP_PICTURE_DAYS = 30

MAX_ANSWER = 256 * 1024
MAX_PATCH = 5 * 1024 * 1024
MAX_LOG = 20 * 1024 * 1024
MAX_PICTURE = 4 * 1024 * 1024
MAX_FILES = 200
MAX_FILE = 2 * 1024 * 1024
MAX_CHANGE = 20 * 1024 * 1024
# A few bytes of a binary patch can unpack into gigabytes, so Git applies it with 2 GiB of memory and 32 MiB per file.
LIMITED = ("prlimit", "--as=2147483648", "--fsize=33554432") if sys.platform == "linux" else ()
# Forgejo takes the description as one push option, which Git limits to 64 KiB after base64.
MAX_BODY = 40_000
PNG = b"\x89PNG\r\n\x1a\n"

JOB = re.compile(r"[0-9]{8}T[0-9]{6}Z-[0-9a-f]{6}")
PICTURE_BRANCH = re.compile(r"refs/heads/(builder-pictures/([0-9]{8})T[0-9]{6}Z-[0-9a-f]{6})\b")

# A workflow file decides what CI runs and with which rights, so a person makes a change to one.
CI_DIRECTORIES = (".github", ".forgejo", ".gitea")
READ_FIRST = re.compile(
    r"(^|/)(AGENTS\.md|CLAUDE\.md|\.mcp\.json|Makefile|package\.json|\.envrc|\.gitattributes"
    r"|\.(claude|agents|codex|githooks|husky|vscode)/.*)$", re.IGNORECASE)

SECRETS = {
    "an API key": r"\bsk-[A-Za-z0-9_-]{20,}",
    "a private key": r"-----BEGIN [A-Z ]*PRIVATE KEY-----",
    "a GitHub token": r"\b(gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})",
    "a Tailscale key": r"\btskey-[a-z]+-[A-Za-z0-9-]{10,}",
    "a 1Password token": r"\bops_[A-Za-z0-9+/=_-]{40,}",
}
# The GitHub repositories are public, and a pushed commit stays readable there for good.
PRIVATE = {
    "a tailnet address": r"\b100\.(?!64\.0\.0\b|100\.100\.100\b)(6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}\b",
    "a tailnet name": r"\b[a-z0-9-]+\.ts\.net\b",
}


class Stop(Exception):
    """The job ends here; the fields follow the result of agent-dispatch."""

    def __init__(self, reason: str, summary: str, status: str = "failed"):
        super().__init__(summary)
        self.reason, self.summary, self.status = reason, summary, status


class Unreachable(Exception):
    """The connection failed, so nothing is known about the job."""


@dataclass(frozen=True)
class Config:
    host: str
    vmid: int
    forgejo_url: str
    private: dict[str, str]

    @classmethod
    def load(cls, directory: Path) -> Config:
        file, patterns = directory / "builder.env", directory / "private-patterns"
        if not file.exists():
            raise Stop("setup", f"no builder is configured in {file}", "blocked")
        values = dict(re.findall(r"^([A-Z_]+)=(\S*)\s*$", file.read_text(), re.MULTILINE))
        host, vmid = values.get("BUILDER_HOST", ""), values.get("BUILDER_VMID", "")
        if not re.fullmatch(r"[A-Za-z0-9.-]+", host) or not vmid.isdigit():
            raise Stop("setup", f"{file} must name BUILDER_HOST and BUILDER_VMID")
        private = dict(PRIVATE)
        for number, line in enumerate(patterns.read_text().splitlines() if patterns.exists() else [], 1):
            if line.strip() and not line.startswith("#"):
                try:
                    re.compile(line)
                except re.error as error:
                    raise Stop("setup", f"line {number} of {patterns} is not a regular expression") from error
                private[f"a private detail (pattern {number})"] = line
        return cls(host, int(vmid), values.get("FORGEJO_URL", "").rstrip("/"), private)


@dataclass(frozen=True)
class Builder:
    """The builder's job control, reached through its hypervisor because the container accepts no connection."""

    host: str
    vmid: int

    def call(self, *words: str, stdin: BinaryIO | None = None, limit: int = 4096, timeout: int = 120) -> bytes:
        command = f"pct exec {self.vmid} -- /usr/local/sbin/build-job {' '.join(words)}"
        ssh = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", "-o", "ServerAliveInterval=15",
               f"root@{self.host}", command]
        with subprocess.Popen(ssh, stdin=stdin or subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE) as process:
            alarm = threading.Timer(timeout, process.kill)
            alarm.start()
            try:
                output = process.stdout.read(limit + 1)
                if len(output) > limit:
                    process.kill()
                    raise Stop("invalid_output", f"the builder's answer to {words[0]} is larger than {limit} bytes")
                errors = process.stderr.read(4096)
                code = process.wait()
            finally:
                alarm.cancel()
        if code < 0:
            raise Unreachable("the builder did not answer in time")
        reason = one_line(errors.decode(errors="replace"), 500).removeprefix("build-job: ")
        if code == 255:
            raise Unreachable(reason)
        if code:
            raise Stop("busy" if code == BUSY else "setup", f"the builder refused: {reason}",
                       "blocked" if code == BUSY else "failed")
        return output

    def collect(self, job: str, name: str, limit: int) -> bytes | None:
        """A file the job handed over, or nothing when it is missing or too large."""
        for _ in range(FETCH_ATTEMPTS):
            try:
                return self.call("fetch", job, name, limit=limit, timeout=300)
            except Stop:
                return None
            except Unreachable:
                time.sleep(POLL_SECONDS)
        return None


class Git:
    def __init__(self, directory: Path):
        self.directory = directory

    def __call__(self, *words: str, stdin: bytes = b"", env: dict[str, str] | None = None, stderr: bool = False,
                 under: tuple[str, ...] = ()) -> bytes:
        done = subprocess.run([*under, "git", "-c", "core.hooksPath=/dev/null", "-c", "core.quotePath=false", *words],
                              cwd=self.directory, input=stdin, capture_output=True, env={**os.environ, **(env or {})},
                              timeout=600, check=True)
        return done.stderr if stderr else done.stdout

    def text(self, *words: str, **options) -> str:
        return self(*words, **options).decode(errors="replace").strip()


@dataclass(frozen=True)
class Answer:
    status: str
    summary: str
    title: str
    description: str
    undo: str
    checks: list[tuple[str, str]]
    check_live: list[str]
    followups: list[str]
    captions: list[str]
    uncommitted: list[str]
    cost_usd: float | None
    stop_reason: str | None

    @classmethod
    def parse(cls, raw: bytes) -> Answer:
        try:
            data = json.loads(raw)
            if data["status"] not in ("ok", "blocked", "failed"):
                raise ValueError("unknown status")
            cost = data.get("cost_usd")
            return cls(
                status=data["status"],
                summary=clean(data["summary"], 1500) or "The builder gave no summary.",
                title=one_line(data["title"], 100),
                description=clean(data["description"], 6000),
                undo=clean(data["undo"], 600),
                checks=[(one_line(check["command"], 200), one_line(check["outcome"], 300)) for check in data["checks"][:12]],
                check_live=[one_line(line, 400) for line in data["check_live"][:12]],
                followups=[one_line(line, 400) for line in data["followups"][:12]],
                captions=[one_line(picture["caption"], 200) for picture in data["pictures"][:8]],
                uncommitted=[one_line(line, 200) for line in data.get("uncommitted", [])[:20]],
                cost_usd=float(cost) if isinstance(cost, (int, float)) and math.isfinite(cost) else None,
                stop_reason=one_line(data["stop_reason"], 40) if data.get("stop_reason") else None,
            )
        except (ValueError, KeyError, TypeError, AttributeError, ArithmeticError, RecursionError) as error:
            raise Stop("invalid_output", f"the builder's answer does not have the agreed shape: {type(error).__name__}") from error


def clean(text: str, limit: int) -> str:
    """Text without control or invisible characters, co-author trailers, or names that would notify somebody."""
    text = "".join(c for c in text.replace("\r\n", "\n") if c in "\n\t" or c.isprintable())
    text = re.sub(r"(?im)^\s*co-authored-by:.*$", "", text)
    return re.sub(r"(?<!\w)@(?=\w)", "@\u200b", text).strip()[:limit]


def one_line(text: str, limit: int) -> str:
    return " ".join(clean(text, limit).split())


def inert(markdown: str) -> str:
    """Markdown whose tags, comments and pictures show as text, so opening the page loads nothing."""
    return re.sub(r"<(?=[A-Za-z/!?])", "<\u200b", markdown).replace("![", "!\u200b[")


def code(text: str) -> str:
    """Text in code marks, which it cannot end."""
    return "`" + text.replace("`", "'") + "`"


@dataclass
class Change:
    tree: str
    paths: list[str] = field(default_factory=list)
    read_first: list[str] = field(default_factory=list)


def refuse(place: str, reason: str) -> Stop:
    return Stop("refused", f"the change was built but not published: {one_line(place, 200)} {reason}")


def too_many(files: int) -> Stop:
    return refuse(f"{files} files", f"are more than the {MAX_FILES} one review can take; ask for less at a time")


def stays_inside(path: str, target: str) -> bool:
    """Whether a link climbs only at its start and not past the top, so no other link on its way can lead it out."""
    parts = target.split("/")
    climb = next((place for place, part in enumerate(parts) if part != ".."), len(parts))
    down = {part.lower() for part in parts[climb:]}
    return target.isprintable() and parts[0] != "" and climb <= path.count("/") and not down & {"..", ".git"}


def reason_of(error: subprocess.SubprocessError) -> str:
    if isinstance(error, subprocess.TimeoutExpired):
        return f"{error.cmd[0]} took too long"
    return one_line((getattr(error, "stderr", None) or b"").decode(errors="replace"), 300) or str(error)


def apply_patch(scratch: Git, start: str, patch: bytes) -> str:
    # Counted before anything is unpacked, because each of these can fill the limits below.
    files = len(re.findall(rb"^diff --git ", patch, re.MULTILINE))
    if files > MAX_FILES:
        raise too_many(files)
    index = {"GIT_INDEX_FILE": str(scratch.directory / "change.index")}
    scratch("read-tree", start, env=index)
    try:
        scratch("apply", "--cached", "--whitespace=nowarn", "-", stdin=patch, env=index, under=LIMITED)
        return scratch.text("write-tree", env=index)
    except subprocess.CalledProcessError as error:
        raise Stop("invalid_output", f"the builder's patch does not apply: {reason_of(error)}") from error


def check_tree(scratch: Git, start: str, tree: str) -> Change:
    fields = scratch("diff-tree", "-r", "-z", "--raw", "--no-renames", start, tree).decode(errors="surrogateescape").split("\0")
    entries = [(meta.split()[1], meta.split()[3], path) for meta, path in zip(fields[::2], fields[1::2], strict=False)]
    if len(entries) > MAX_FILES:
        raise too_many(len(entries))
    change, total = Change(tree), 0
    for mode, blob, path in entries:
        parts = path.lower().split("/")
        if not path.isprintable():
            raise refuse(ascii(path), "is a name with characters that cannot be shown")
        if parts[0] in CI_DIRECTORIES:
            raise refuse(path, "belongs to CI and decides what runs with which rights; change it in a session of your own")
        if mode == "160000" or parts[-1] == ".gitmodules":
            raise refuse(path, "adds a submodule")
        if mode != "000000":
            size = int(scratch.text("cat-file", "-s", blob))
            total += size
            if size > MAX_FILE or total > MAX_CHANGE:
                raise refuse(path, "makes the change too large")
        change.paths.append(path)
        if READ_FIRST.search(path):
            change.read_first.append(path)
    # Every link of the tree, because a change next to an old one can alter where that leads.
    for entry in scratch("ls-tree", "-r", "-z", tree).decode(errors="surrogateescape").split("\0"):
        if entry.startswith("120000 "):
            meta, path = entry.split("\t", 1)
            if not stays_inside(path, scratch("cat-file", "blob", meta.split()[2]).decode(errors="surrogateescape")):
                raise refuse(path, "is a link that could lead out of the repository")
    return change


def check_words(scratch: Git, start: str, tree: str, text: str, patterns: dict[str, str]) -> None:
    """Refuse what must not be published; the message names the place, never the match."""
    # Added lines get a mark of their own, so none can pass for a file header, and --text looks into every file.
    diff = scratch("diff-tree", "-p", "-U0", "--text", "--no-renames", "--no-color", "--no-ext-diff", "--no-textconv",
                   "--output-indicator-new=>", start, tree).decode(errors="replace")
    path, places = "", [("the pull request text", text)]
    for line in diff.split("\n"):
        if line.startswith("+++ "):
            path = line.removeprefix("+++ ").removeprefix("b/")
            places.append((path, path))
        elif line.startswith(">"):
            places.append((path, line[1:]))
    for name, pattern in patterns.items():
        found = re.compile(pattern, re.IGNORECASE)
        for place, words in places:
            if found.search(words):
                raise refuse(place, f"contains {name}")


@dataclass(frozen=True)
class Remote:
    """Where the pull request goes: GitHub through gh, or Forgejo through a push to refs/for."""

    url: str
    forgejo_url: str

    @property
    def github(self) -> bool:
        return re.search(r"(^|[/@])github\.com[/:]", self.url) is not None

    @property
    def name(self) -> str:
        return "/".join(re.split(r"[/:]", self.url.removesuffix(".git"))[-2:])

    def fetch_head(self, repo: Git, delivery: dict[str, str]) -> str:
        """The current commit of an open pull request, with whatever a person has pushed to it since."""
        url = delivery["url"]
        gone = Stop("usage", f"{url} is no longer open; ask for a new change instead", "blocked")
        # Asked before the fetch, because a merge may have deleted the branch.
        if self.github:
            state = subprocess.run(["gh", "pr", "view", url, "--json", "state", "--jq", ".state"], capture_output=True,
                                   timeout=120, check=True).stdout.strip()
            if state != b"OPEN":
                raise gone
        head = f"refs/heads/{delivery['branch']}" if self.github else f"refs/pull/{url.rsplit('/', 1)[1]}/head"
        repo("fetch", "--quiet", "origin", head)
        commit = repo.text("rev-parse", "FETCH_HEAD")
        if not self.github and repo.text("merge-base", commit, "refs/remotes/origin/main") == commit:
            raise gone
        return commit

    def deliver(self, scratch: Git, commit: str, branch: str, title: str, body: str, url: str | None) -> str:
        """Push the commit and return the address of its pull request, which exists already when a url is given."""
        if self.github:
            scratch("push", self.url, f"{commit}:refs/heads/{branch}")
            if url:
                return url
            command = ["gh", "pr", "create", "--repo", self.name, "--base", "main", "--head", branch, "--title", title,
                       "--body-file", "-"]
            output = subprocess.run(command, input=body.encode(), capture_output=True, timeout=120, check=True).stdout
        else:
            description = base64.b64encode(body.encode()).decode()
            output = scratch("push", "-o", f"title={title}", "-o", f"description={{base64}}{description}", self.url,
                             f"{commit}:refs/for/main/{branch}", stderr=True)
        found = re.search(r"https?://\S+/pulls?/\d+", output.decode(errors="replace"))
        if not found:
            raise Stop("error", f"the change was pushed as {branch}, but no pull request address came back")
        return found.group()

    def push_pictures(self, scratch: Git, job: str, pictures: list[bytes], identity: dict[str, str]) -> str:
        """Pictures get a branch of their own, away from the change, which a later job deletes when it is old."""
        blobs = [scratch.text("hash-object", "-w", "--stdin", stdin=picture) for picture in pictures]
        listing = "".join(f"100644 blob {blob}\t{number}.png\n" for number, blob in enumerate(blobs, 1))
        tree = scratch.text("mktree", stdin=listing.encode())
        commit = scratch.text("commit-tree", tree, "-m", f"Pictures of build job {job}", env=identity)
        oldest = time.strftime("%Y%m%d", time.gmtime(time.time() - KEEP_PICTURE_DAYS * 86400))
        known = PICTURE_BRANCH.findall(scratch.text("ls-remote", self.url, "refs/heads/builder-pictures/*"))
        old = [f":refs/heads/{name}" for name, day in known if day < oldest]
        scratch("push", self.url, f"{commit}:refs/heads/builder-pictures/{job}", *old)
        return f"{self.forgejo_url}/{self.name}/raw/commit/{commit}"


def write_body(answer: Answer, change: Change, pictures: list[str], job: str) -> str:
    sections = {
        "Read these first": [f"- {code(path)} steers an agent, runs by itself or hides part of a diff" for path in change.read_first],
        "Pictures": pictures,
        "Checks the builder ran": [f"- {code(command)}: {inert(outcome)}" for command, outcome in answer.checks],
        "To check on the live system after merging": [f"- [ ] {inert(line)}" for line in answer.check_live],
        "Undo": [inert(answer.undo)] if answer.undo else [],
        "Left for later": [f"- {inert(line)}" for line in answer.followups],
        "Changed by the builder but not committed": [f"- {code(path)}" for path in answer.uncommitted],
    }
    text = inert(answer.description or answer.summary)
    for title, lines in sections.items():
        if lines:
            text += f"\n\n## {title}\n\n" + "\n".join(lines)
    text = text.encode()[:MAX_BODY].decode(errors="ignore")
    return (f"{text}\n\n---\n\nMade unattended by build job `{job}`. "
            "Nobody has read it yet: until you have, let CI run it and nothing else.\n")


def publish(scratch: Git, remote: Remote, builder: Builder, job_dir: Path, answer: Answer, start: str, branch: str,
            url: str | None, identity: dict[str, str], patterns: dict[str, str]) -> tuple[str, Change]:
    job = job_dir.name
    patch = builder.collect(job, "change.patch", MAX_PATCH)
    if not patch:
        raise Stop("invalid_output", "the builder says it is done, but it handed over no change or one that is too large")
    (job_dir / "change.patch").write_bytes(patch)
    change = check_tree(scratch, start, apply_patch(scratch, start, patch))
    if not change.paths:
        raise Stop("invalid_output", "the builder says it is done, but its patch changes nothing")

    title = answer.title or one_line(answer.summary, 100)
    message = f"{title}\n\n{answer.description}".strip() + "\n"
    check_words(scratch, start, change.tree, f"{message}\n{write_body(answer, change, answer.captions, job)}", patterns)

    lines = []
    if remote.forgejo_url and not remote.github:
        found = [(caption, builder.collect(job, f"picture-{number}.png", MAX_PICTURE))
                 for number, caption in enumerate(answer.captions, 1)]
        found = [(caption, picture) for caption, picture in found if picture and picture.startswith(PNG)]
        if found:
            base = remote.push_pictures(scratch, job, [picture for _, picture in found], identity)
            lines = [f"{inert(caption)}\n\n![]({base}/{number}.png)\n" for number, (caption, _) in enumerate(found, 1)]

    commit = scratch.text("commit-tree", change.tree, "-p", start, "-F", "-", stdin=message.encode(), env=identity)
    url = remote.deliver(scratch, commit, branch, title, write_body(answer, change, lines, job), url)
    (job_dir / "delivery.json").write_text(json.dumps({"branch": branch, "url": url, "commit": commit}) + "\n")
    return url, change


def submit(builder: Builder, job: str, bundle: Path, branch: str, start: str, prompt: str) -> None:
    with tempfile.TemporaryFile(dir=bundle.parent) as parcel:
        with tarfile.open(fileobj=parcel, mode="w") as archive:
            for name, data in (("request.json", json.dumps({"branch": branch, "start": start}).encode()),
                               ("prompt.md", prompt.encode())):
                entry = tarfile.TarInfo(name)
                entry.size = len(data)
                archive.addfile(entry, io.BytesIO(data))
            archive.add(bundle, "repo.bundle")
        parcel.seek(0)
        builder.call("submit", job, stdin=parcel, timeout=600)


def wait(builder: Builder, job: str) -> dict:
    deadline, lost = time.monotonic() + MAX_WAIT, 0
    while time.monotonic() < deadline:
        time.sleep(POLL_SECONDS)
        try:
            state = json.loads(builder.call("status", job))
            running = state["state"] == "running"
        except (Stop, Unreachable, ValueError, KeyError, TypeError) as error:
            lost += 1
            if lost >= MAX_LOST_POLLS:
                raise Stop("error", f"lost contact with the builder: {error}") from error
            continue
        lost = 0
        if not running:
            return state
    raise Stop("timeout", "the builder did not finish in time")


def read_answer(builder: Builder, job: str, state: dict, job_dir: Path) -> Answer:
    for name in ("setup.log", "worker.log"):
        (job_dir / name).write_bytes(builder.collect(job, name, MAX_LOG) or b"")
    raw = builder.collect(job, "result.json", MAX_ANSWER)
    if raw:
        return Answer.parse(raw)
    if state.get("exit_status") == "TERM" and state.get("result") == "success":
        raise Stop("stopped", "the build was stopped")
    if state.get("result") == "timeout":
        raise Stop("timeout", "the build ran into its time limit")
    detail = one_line(str(state.get("detail") or state.get("result") or "the builder restarted"), 500)
    raise Stop("error", f"the build ended without a usable answer: {detail}")


def build(job_dir: Path, repo_dir: Path, config: Config) -> dict:
    job, repo = job_dir.name, Git(repo_dir)
    builder = Builder(config.host, config.vmid)
    request = json.loads((job_dir / "request.json").read_text())
    prompt = f"# Request for {request['repo']}\n\n{(job_dir / 'prompt').read_text()}\n"

    with tempfile.TemporaryDirectory(dir=job_dir, prefix="scratch.") as directory:
        # A repository of its own that borrows the checkout's objects, so nothing from the builder enters the checkout.
        scratch = Git(Path(directory))
        bundle = scratch.directory / "repo.bundle"
        try:
            remote = Remote(repo.text("remote", "get-url", "--push", "origin"), config.forgejo_url)
            person = {"NAME": repo.text("config", "user.name"), "EMAIL": repo.text("config", "user.email")}
            identity = {f"GIT_{role}_{key}": value for role in ("AUTHOR", "COMMITTER") for key, value in person.items()}
            repo("fetch", "--quiet", "origin", "+refs/heads/main:refs/remotes/origin/main")
            start = repo.text("rev-parse", "refs/remotes/origin/main")
            heads, branch, url = {"main": start}, f"builder/{job}", None
            if request.get("resume_of"):
                delivery = json.loads((job_dir.parent / request["resume_of"] / "delivery.json").read_text())
                branch, url = delivery["branch"], delivery["url"]
                start = heads[branch] = remote.fetch_head(repo, delivery)
                prompt += "\nThis continues an open pull request: the commits on your branch since main are the work so far.\n"
            scratch("init", "--quiet", "--bare", ".")
            objects = repo.text("rev-parse", "--path-format=absolute", "--git-path", "objects")
            (scratch.directory / "objects/info/alternates").write_text(f"{objects}\n")
            for name, commit in heads.items():
                scratch("update-ref", f"refs/heads/{name}", commit)
            scratch("bundle", "create", "--quiet", str(bundle), "--branches")
        except subprocess.SubprocessError as error:
            raise Stop("setup", f"the repository could not be prepared: {reason_of(error)}") from error

        submit(builder, job, bundle, branch, branch if url else "main", prompt)
        bundle.unlink()
        answer = read_answer(builder, job, wait(builder, job), job_dir)
        result = {"status": answer.status, "summary": answer.summary, "artifacts": [], "approval": None,
                  "followups": answer.followups, "cost_usd": answer.cost_usd, "stop_reason": answer.stop_reason}
        if answer.status == "ok":
            patterns = SECRETS | config.private if remote.github else SECRETS
            try:
                url, change = publish(scratch, remote, builder, job_dir, answer, start, branch, url, identity, patterns)
            except Stop as stop:
                return result | {"status": stop.status, "summary": stop.summary, "stop_reason": stop.reason}
            except subprocess.SubprocessError as error:
                return result | {"status": "failed", "stop_reason": "error",
                                 "summary": f"the change was built but not published: {reason_of(error)}"}
            result["artifacts"] = [{"kind": "pull_request", "ref": url}]
            if change.read_first:
                result["summary"] += f"\nRead first: {', '.join(change.read_first)}"

    # A change that could not be published stays on the builder until it is pruned; nothing else is needed there.
    try:
        builder.call("remove", job)
    except (Stop, Unreachable) as error:
        print(f"build_change: job {job} was not removed from the builder: {error}", file=sys.stderr)
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["build", "stop"])
    parser.add_argument("job_dir", type=Path)
    parser.add_argument("repo_dir", type=Path)
    parser.add_argument("--config", type=Path, default=Path.home() / ".config/agent-dispatch")
    arguments = parser.parse_args()
    result = {"status": "ok", "summary": "the build was stopped", "artifacts": [], "approval": None, "followups": [],
              "cost_usd": None, "stop_reason": None}
    try:
        if not JOB.fullmatch(arguments.job_dir.name):
            raise Stop("usage", "malformed job id", "blocked")
        config = Config.load(arguments.config)
        if arguments.action == "stop":
            Builder(config.host, config.vmid).call("stop", arguments.job_dir.name)
        else:
            result = build(arguments.job_dir, arguments.repo_dir, config)
    except Stop as stop:
        result |= {"status": stop.status, "summary": stop.summary, "stop_reason": stop.reason}
    except Unreachable as error:
        result |= {"status": "failed", "summary": f"the builder cannot be reached: {error}", "stop_reason": "setup"}
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
