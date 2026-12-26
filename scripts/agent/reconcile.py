"""What became of the pull requests that builds opened: their checks, their merge and their deploy. See docs/board.md.

It only asks: GitHub through gh, Forgejo with a token that can read, and the hosts through hactl and Komodo.
An answer that does not come leaves what is known as it was, so an outage never changes a card.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import urllib.request
from collections.abc import Callable
from pathlib import Path
from urllib.parse import quote

from progress import Cleaner

JOB = re.compile(r"([0-9]{8})T([0-9]{6})Z-[0-9a-f]{6}")
PULL = re.compile(r"(https://[A-Za-z0-9.-]+)/([\w.-]+/[\w.-]+)/pulls?/([0-9]{1,9})")
COMMIT = re.compile(r"[0-9a-f]{40}")
GITHUB_URL = "https://github.com"
# Asked again this often while something can still happen, and otherwise.
OPEN_SECONDS, QUIET_SECONDS = 120, 900
DEPLOY_SECONDS = 300
# How long a merged change may wait for Komodo before a person should look.
KOMODO_SECONDS = 3 * 3600
MAX_ANSWER = 4 * 1024 * 1024
EXCERPT_LINES = 40
RED = {"FAILURE", "TIMED_OUT", "CANCELLED", "STARTUP_FAILURE", "ACTION_REQUIRED", "ERROR"}


class NoAnswer(Exception):
    """Whoever was asked did not answer in a usable way."""


def run(*command: str, folder: Path | None = None, seconds: int = 60) -> str:
    try:
        done = subprocess.run(command, cwd=folder, stdin=subprocess.DEVNULL, capture_output=True, timeout=seconds, check=True)
    except (OSError, subprocess.SubprocessError) as error:
        raise NoAnswer(f"{Path(command[0]).name} {command[1] if len(command) > 1 else ''}: {type(error).__name__}") from error
    return done.stdout[:MAX_ANSWER].decode(errors="replace")


def fetch(url: str, token: str) -> bytes:
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"Authorization": f"token {token}"}), timeout=20) as answer:
            return answer.read(MAX_ANSWER)
    except (OSError, ValueError) as error:
        raise NoAnswer(f"Forgejo: {type(error).__name__}") from error


def read(text: str | bytes) -> object:
    try:
        return json.loads(text)
    except (ValueError, RecursionError) as error:
        raise NoAnswer("an answer that is no JSON") from error


def excerpt(log: str, clean: Cleaner) -> str:
    """The end of a log up to its last error, without the time in front of each line."""
    lines = [clean(re.sub(r"^\S*\d{4}-\d\d-\d\dT[\d:.]+Z?\s?", "", line.rpartition("\t")[2]), 300) for line in log.splitlines()[-2000:]]
    lines = [line for line in lines if line]
    errors = [number for number, line in enumerate(lines) if re.search(r"##\[error\]|\berror\b|\bFAILED\b|\bfailed\b|Traceback", line)]
    end = min(len(lines), errors[-1] + 5) if errors else len(lines)
    return "\n".join(lines[max(0, end - EXCERPT_LINES):end])[-3000:]


class GitHub:
    def __init__(self, clean: Cleaner, ask: Callable[..., str] = run):
        self.clean, self.ask, self.me = clean, ask, ""

    def look(self, url: str, name: str, number: str, known: dict) -> dict:
        self.me = self.me or self.ask("gh", "api", "user", "--jq", ".login").strip()
        pull = read(self.ask("gh", "pr", "view", number, "--repo", name, "--json", "state,author,mergeCommit,headRefOid,mergedAt,statusCheckRollup"))
        if not self.me or pull["author"]["login"] != self.me:
            raise NoAnswer(f"{url} was opened by somebody else")
        found = {"state": pull["state"].lower(), "head": pull["headRefOid"], "merge": (pull["mergeCommit"] or {}).get("oid"), "ci": "", "ci_url": f"{url}/checks"}
        checks = pull["statusCheckRollup"] or []
        ended = [check.get("conclusion") or check.get("state") or "" for check in checks]
        broken = [check for check, end in zip(checks, ended, strict=True) if end in RED]
        if broken:
            found["ci"], found["ci_url"] = "red", broken[0].get("detailsUrl") or broken[0].get("targetUrl") or found["ci_url"]
        elif checks:
            found["ci"] = "pending" if any(end in ("", "PENDING", "EXPECTED") for end in ended) else "green"
        if broken and (known.get("ci"), known.get("ci_url")) != ("red", found["ci_url"]):
            if job := re.search(r"/actions/runs/(\d+)", found["ci_url"]):
                found["ci_excerpt"] = excerpt(self.ask("gh", "run", "view", job[1], "--repo", name, "--log-failed"), self.clean)
        return found


class Forgejo:
    def __init__(self, url: str, token: str, user: str, clean: Cleaner, ask: Callable[[str, str], bytes] = fetch):
        self.url, self.token, self.user, self.clean, self.ask = url.rstrip("/"), token, user, clean, ask

    def get(self, path: str) -> bytes:
        return self.ask(f"{self.url}/api/v1/repos/{path}", self.token)

    def look(self, url: str, name: str, number: str, known: dict) -> dict:
        pull = read(self.get(f"{name}/pulls/{number}"))
        if not self.user or pull["user"]["login"] != self.user:
            raise NoAnswer(f"{url} was opened by somebody else")
        head = pull["head"]["sha"]
        if not COMMIT.fullmatch(str(head)):
            raise NoAnswer("a head that is no commit")
        found = {"state": "merged" if pull["merged"] else pull["state"], "head": head, "merge": pull.get("merge_commit_sha") if pull["merged"] else None,
                 "ci_url": f"{self.url}/{name}/actions"}
        checks = read(self.get(f"{name}/commits/{head}/status"))
        state = checks.get("state") if checks.get("total_count") else ""
        found["ci"] = {"success": "green", "warning": "green", "pending": "pending", "failure": "red", "error": "red"}.get(state, "")
        if found["ci"] == "red":
            broken = next((check for check in checks["statuses"] if check.get("status") in ("failure", "error")), {})
            place = str(broken.get("target_url") or "")
            found["ci_url"] = place if place.startswith(f"{self.url}/") else f"{self.url}{place}" if place.startswith("/") else found["ci_url"]
            if (known.get("ci"), known.get("head")) != ("red", head):
                try:
                    found["ci_excerpt"] = self.excerpt(name, head)
                except (NoAnswer, KeyError, TypeError):
                    found["ci_excerpt"] = self.clean(broken.get("description"), 300)
        return found

    def issues(self, name: str) -> list[dict]:
        """The open issues that a workflow opened, such as that of a nightly run."""
        found = read(self.get(f"{name}/issues?state=open&type=issues&limit=50"))
        return [{"number": int(issue["number"]), "title": self.clean(issue["title"], 100), "url": f"{self.url}/{name}/issues/{int(issue['number'])}"}
                for issue in found if issue["user"]["login"] == "forgejo-actions"]

    def excerpt(self, name: str, head: str) -> str:
        runs = read(self.get(f"{name}/actions/runs?head_sha={quote(head)}&status=failure&limit=1"))["workflow_runs"]
        jobs = read(self.get(f"{name}/actions/runs/{int(runs[0]['id'])}/jobs"))
        jobs = jobs.get("jobs", []) if isinstance(jobs, dict) else jobs
        job = next(job for job in jobs if "failure" in (job.get("conclusion"), job.get("status")))
        return excerpt(self.get(f"{name}/actions/jobs/{int(job['id'])}/logs").decode(errors="replace"), self.clean)


class Deploys:
    """Whether a merged change runs where it should."""

    def __init__(self, projects: Path, merge_deploy: Path, clean: Cleaner, ask: Callable[..., str] = run):
        self.projects, self.merge_deploy, self.clean, self.ask = projects, merge_deploy, clean, ask
        self.answers: dict[str, object] = {}

    def once(self, name: str, asked: Callable[[], object]) -> object:
        """One answer for all pull requests of a pass."""
        if name not in self.answers:
            self.answers[name] = asked()
        return self.answers[name]

    def holds(self, folder: Path, commit: str, merge: str) -> bool:
        """Whether the commit that runs contains the merge; one that this checkout does not know does not count."""
        try:
            self.ask("git", "-C", str(folder), "merge-base", "--is-ancestor", merge, commit)
        except NoAnswer:
            return False
        return True

    def refresh(self, folder: Path) -> None:
        self.once(f"fetch {folder}", lambda: self.ask("git", "-C", str(folder), "fetch", "--quiet", "--no-write-fetch-head", "origin",
                                                      "+refs/heads/main:refs/remotes/origin/main"))

    def look(self, repo: str, merge: str, waited: float) -> dict:
        match repo:
            case "ha-config":
                return self.home(merge)
            case "komodo-app-stacks":
                return self.stacks(merge, waited)
        return {"deploy": "none", "deploy_note": ""}

    def home(self, merge: str) -> dict:
        folder = self.projects / "ha-config"
        self.refresh(folder)
        report = str(self.once("hactl", lambda: self.ask(str(folder / "hactl"), "status", folder=folder, seconds=180)))
        hosts = re.findall(r"^status (\S+)\n\s+record\s+([0-9a-f]{7,40}),.*?phase (\w+)", report, re.MULTILINE)
        if len(hosts) != len(re.findall(r"^status \S+", report, re.MULTILINE)) or not hosts:
            raise NoAnswer("hactl does not tell what every host runs")
        behind = [host for host, commit, phase in hosts if phase != "done" or not self.holds(folder, commit, merge)]
        if not behind:
            return {"deploy": "done", "deploy_note": f"Runs on {', '.join(host for host, _, _ in hosts)}."}
        try:
            items = json.loads(self.merge_deploy.read_text())["items"]
            item = next((item for item in items if item["merge"] == merge), None)
        except (OSError, ValueError, KeyError, TypeError):
            items = item = None
        if item and item["state"] in ("waiting", "running", "failed", "by hand"):
            return {"deploy": item["state"], "deploy_note": self.clean(item.get("note"), 400)}
        why = "It is not deployed by itself here" if items is None else "It has no label for the deploy"
        return {"deploy": "by hand", "deploy_note": f"{why}; {', '.join(behind)} runs an older commit."}

    def stacks(self, merge: str, waited: float) -> dict:
        folder = self.projects / "komodo-app-stacks"
        self.refresh(folder)
        changed = self.ask("git", "-C", str(folder), "diff", "--name-only", f"{merge}^1", merge).splitlines()
        names = {match[1] for path in changed if (match := re.match(r"services/([^/]+)/", path))}
        if not names:
            return {"deploy": "none", "deploy_note": ""}
        known = read(str(self.once("komodo", lambda: self.ask(str(self.projects / "homelab-infra/bin/komodo"), "stacks", seconds=90))))
        folders = [path.rpartition("/")[2] for path in self.ask("git", "-C", str(folder), "ls-tree", "--name-only", merge, "services/").splitlines()]
        stacks = {stack["name"]: stack["info"] for stack in known if folder_of(stack["name"], folders) in names}
        if not stacks:
            return {"deploy": "none", "deploy_note": ""}
        behind = sorted(name for name, info in stacks.items() if not self.holds(folder, str(info.get("deployed_hash") or "none"), merge))
        ill = sorted(name for name, info in stacks.items() if info.get("state") != "running")
        if not behind and not ill:
            return {"deploy": "done", "deploy_note": f"Runs in {', '.join(sorted(stacks))}."}
        if waited < KOMODO_SECONDS:
            return {"deploy": "running", "deploy_note": f"Komodo has yet to bring up {', '.join(behind or ill)}."}
        return {"deploy": "failed", "deploy_note": f"Komodo has not brought up {', '.join(behind or ill)} since the merge."}


def folder_of(stack: str, folders: list[str]) -> str:
    """Where a stack comes from: caddy-home and caddy-vps both come from caddy."""
    return max((name for name in folders if stack == name or stack.startswith(f"{name}-")), key=len, default="")


def delivered(jobs: Path, oldest: str) -> dict[str, dict]:
    """The pull requests of the change jobs since that day, by address; a later job on the same one counts for the card."""
    pulls: dict[str, dict] = {}
    for folder in sorted(jobs.iterdir()) if jobs.is_dir() else []:
        if not JOB.fullmatch(folder.name) or folder.name[:8] < oldest:
            continue
        try:
            delivery = json.loads((folder / "delivery.json").read_text())
            request = json.loads((folder / "request.json").read_text())
        except (OSError, ValueError):
            continue
        entry = pulls.setdefault(delivery["url"], {"url": delivery["url"], "repo": request["repo"], "card": None, "jobs": []})
        entry["jobs"].append(folder.name)
        entry["card"] = request.get("card") or entry["card"]
        for name, file in (("review", "result.json"), ("pictures", "pictures.json")):
            try:
                found = json.loads((folder / file).read_text())
            except (OSError, ValueError):
                continue
            if found := found.get("review") if name == "review" else found:
                entry[name] = found
    return pulls


def settled(entry: dict) -> bool:
    return entry.get("state") == "merged" and entry.get("deploy") in ("none", "done")


class Reconciler:
    def __init__(self, projects: Path, github: GitHub, forgejo: Forgejo | None, deploys: Deploys, ask: Callable[..., str] = run):
        self.projects, self.github, self.forgejo, self.deploys, self.ask = projects, github, forgejo, deploys, ask

    def side(self, entry: dict) -> tuple[GitHub | Forgejo, str, str] | None:
        """Who to ask about a pull request, if it lies where the checkout of its repository comes from."""
        match = PULL.fullmatch(entry["url"])
        if not match or not re.fullmatch(r"[a-z0-9][a-z0-9-]*", entry["repo"]):
            return None
        origin = self.ask("git", "-C", str(self.projects / entry["repo"]), "remote", "get-url", "origin").strip()
        if "/".join(re.split(r"[/:]", origin.removesuffix(".git"))[-2:]) != match[2]:
            return None
        if match[1] == GITHUB_URL:
            return (self.github, match[2], match[3]) if re.search(r"(^|[/@])github\.com[/:]", origin) else None
        return (self.forgejo, match[2], match[3]) if self.forgejo and match[1] == self.forgejo.url else None

    def pushed(self, repo: str, head: str) -> bool:
        """Whether main has the commits of a closed pull request, because somebody merged it with git."""
        folder = self.projects / repo
        self.deploys.refresh(folder)
        return self.deploys.holds(folder, "refs/remotes/origin/main", head)

    def look(self, entry: dict, known: dict, now: float) -> dict:
        """The entry as it is now. Only its last change of state is dated."""
        found = {**known, **entry}
        side = self.side(entry)
        if not side:
            return found | {"asked_at": now}
        if known.get("state") != "merged":
            told = side[0].look(entry["url"], side[1], side[2], known)
            if told["state"] not in ("open", "merged", "closed"):
                raise NoAnswer("an unknown state")
            if told["state"] == "closed" and self.pushed(entry["repo"], told["head"]):
                told |= {"state": "merged", "merge": told["head"]}
            found |= told
            if told["ci"] != "red":
                found.pop("ci_excerpt", None)
            if told["state"] != known.get("state"):
                found["since"] = now
        if found.get("state") == "merged" and now - known.get("deploy_at", 0) >= (DEPLOY_SECONDS if known.get("deploy") else 0):
            if not COMMIT.fullmatch(str(found.get("merge"))):
                raise NoAnswer("a merge that is no commit")
            found |= self.deploys.look(entry["repo"], found["merge"], now - found["since"]) | {"deploy_at": now}
        elif found.get("state") != "merged":
            found["deploy"] = "none"
        return found | {"asked_at": now}

    def all(self, pulls: dict[str, dict], known: dict[str, dict], now: float) -> dict[str, dict]:
        """Everything known about these pull requests, after asking about those whose time has come."""
        result = {}
        for url, entry in pulls.items():
            before = known.get(url, {})
            waits = before.get("state") == "open" or before.get("state") == "merged" and before.get("deploy") in ("waiting", "running")
            if settled(before) or now - before.get("asked_at", 0) < (OPEN_SECONDS if waits else QUIET_SECONDS):
                result[url] = {**before, **entry}
                continue
            try:
                result[url] = self.look(entry, before, now)
            except (NoAnswer, KeyError, TypeError, AttributeError, IndexError, StopIteration, ValueError) as error:
                # Not asked again at once, so that an outage costs no more than a good day.
                print(f"reconcile: {url}: {error if isinstance(error, NoAnswer) else type(error).__name__}", file=sys.stderr)
                result[url] = {**before, **entry, "asked_at": now}
        return result
