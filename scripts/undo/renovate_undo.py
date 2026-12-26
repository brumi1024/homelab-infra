#!/usr/bin/env python3
"""Undo a merged Renovate patch update whose Komodo deploy failed. See docs/renovate-undo.md."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import subprocess
import sys
import time
import tomllib
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

LIST_FILE = "undo-stacks.toml"
REQUIRED_CHECK = "validate"
LOOKBACK_HOURS = 72
DEPLOY_WAIT = 30 * 60
CHECK_WAIT = 15 * 60
LINK_WAIT = 10 * 60
MAX_ATTEMPTS = 15
ALERT_AFTER_FAILURES = 15

IMAGE = re.compile(
    r"\s*image:\s*(?P<name>[^\s:@]+(?::\d+/[^\s:@]+)?):(?P<v>v?)(?P<major>\d+)\.(?P<minor>\d+)\.(?P<patch>\d+)"
    r"(?P<digest>@sha256:[0-9a-f]{64})?\s*"
)
COMMIT_HASH = re.compile(r"hash:.*?\b([0-9a-f]{7,40})\b", re.DOTALL)


class UndoFailed(Exception):
    """The undo cannot finish and must not be tried again."""


@dataclass(frozen=True)
class Patch:
    sha: str
    committed: int
    stack: str
    compose_path: str
    komodo_path: str
    old_image: str
    new_image: str

    @property
    def branch(self) -> str:
        return f"undo/{self.stack}-{self.sha[:12]}"

    @property
    def new_version(self) -> str:
        return self.new_image.split("@")[0].rsplit(":", 1)[1]

    @property
    def old_version(self) -> str:
        return self.old_image.split("@")[0].rsplit(":", 1)[1]


class Git:
    def __init__(self, path: Path, url: str):
        self.path = path
        if not (path / "HEAD").exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            subprocess.run(["git", "clone", "--quiet", "--bare", url, str(path)], check=True, timeout=300)

    def run(self, *args: str, data: str | None = None, env: dict[str, str] | None = None) -> str:
        result = subprocess.run(
            ["git", "-C", str(self.path), *args],
            input=data, capture_output=True, text=True, timeout=120,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0", **(env or {})},
        )
        if result.returncode:
            raise RuntimeError(f"git {args[0]} failed: {result.stderr.strip()[-300:]}")
        return result.stdout

    def fetch(self) -> None:
        self.run("fetch", "--quiet", "origin", "+refs/heads/main:refs/heads/main")

    def show(self, ref: str, path: str) -> str | None:
        if not self.run("ls-tree", ref, "--", path).strip():
            return None
        return self.run("show", f"{ref}:{path}")

    def recent_commits(self) -> list[tuple[str, int]]:
        log = self.run("log", "--first-parent", "--reverse", f"--since={LOOKBACK_HOURS}.hours", "--format=%H %ct", "main")
        return [(sha, int(ts)) for sha, ts in (line.split() for line in log.splitlines())]

    def contains(self, descendant: str, ancestor: str) -> bool:
        result = subprocess.run(
            ["git", "-C", str(self.path), "merge-base", "--is-ancestor", ancestor, descendant],
            capture_output=True, timeout=60,
        )
        return result.returncode == 0

    def push_restore(self, patch: Patch, message: str) -> None:
        """Push a branch from main in which only the Compose file is back to its previous version."""
        index = self.path / "undo-index"
        index.unlink(missing_ok=True)
        env = {"GIT_INDEX_FILE": str(index)}
        mode, _, blob = self.run("ls-tree", f"{patch.sha}^", "--", patch.compose_path).split("\t")[0].split()
        self.run("read-tree", "main", env=env)
        self.run("update-index", "--cacheinfo", f"{mode},{blob},{patch.compose_path}", env=env)
        tree = self.run("write-tree", env=env).strip()
        commit = self.run("commit-tree", tree, "-p", "main", data=message).strip()
        self.run("push", "--quiet", "--force", "origin", f"{commit}:refs/heads/{patch.branch}")


class GitHub:
    def __init__(self, repo: str):
        self.repo = repo

    def api(self, method: str, path: str, **fields: str):
        command = ["gh", "api", "-X", method, f"repos/{self.repo}/{path}"]
        for key, value in fields.items():
            command += ["-f", f"{key}={value}"]
        result = subprocess.run(command, capture_output=True, text=True, timeout=60)
        if result.returncode:
            raise RuntimeError(f"gh api {method} {path} failed: {result.stderr.strip()[-300:]}")
        return json.loads(result.stdout) if result.stdout.strip() else None

    def is_renovate_merge(self, sha: str) -> bool:
        return any(
            pull["merge_commit_sha"] == sha
            and pull["user"]["login"] == "renovate[bot]"
            and pull["user"]["type"] == "Bot"
            and pull["head"]["ref"].startswith("renovate/")
            and (pull["head"]["repo"] or {}).get("full_name") == self.repo
            for pull in self.api("GET", f"commits/{sha}/pulls")
        )

    def undo_pull(self, branch: str) -> dict | None:
        owner = self.repo.split("/")[0]
        pulls = self.api("GET", f"pulls?state=all&head={owner}:{branch}")
        return pulls[0] if pulls else None

    def check_conclusion(self, sha: str) -> str | None:
        runs = self.api("GET", f"commits/{sha}/check-runs?check_name={REQUIRED_CHECK}")["check_runs"]
        if not runs or any(run["status"] != "completed" for run in runs):
            return None
        return max(runs, key=lambda run: run["id"])["conclusion"]


class Komodo:
    """Reads the credentials once per run, because every `op read` counts against a daily 1Password limit."""

    def __init__(self) -> None:
        self.credentials: tuple[str, str, str] | None = None

    def request(self, endpoint: str, kind: str, params: dict):
        if self.credentials is None:
            vault = os.environ.get("KOMODO_OP_VAULT") or os.environ.get("HOMELAB_OP_VAULT") or "Homelab Ansible"
            host, key, secret = (
                subprocess.run(
                    ["op", "read", f"op://{vault}/Komodo/{field}"],
                    capture_output=True, text=True, timeout=60, check=True,
                ).stdout.strip()
                for field in ("komodo_host", "komodo_api_key", "komodo_api_secret")
            )
            host = host if host.startswith(("http://", "https://")) else f"https://{host}"
            self.credentials = (host.rstrip("/"), key, secret)
        host, key, secret = self.credentials
        return http_post(
            f"{host}/{endpoint}",
            json.dumps({"type": kind, "params": params}).encode(),
            {"Content-Type": "application/json", "X-Api-Key": key, "X-Api-Secret": secret},
        )

    def read(self, kind: str, **params):
        return self.request("read", kind, params)

    def deploys_since(self, stack_id: str, start: int) -> list[dict]:
        return self.read("ListUpdates", query={
            "target.type": "Stack", "target.id": stack_id, "operation": "DeployStack",
            "start_ts": {"$gte": start * 1000}, "no_op": {"$in": [False, None]},
        })["updates"]

    def deploy(self, stack: str) -> str:
        return self.request("execute", "DeployStack", {"stack": stack, "services": []})["_id"]["$oid"]


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect would carry the token to another address."""

    def redirect_request(self, *_args):
        return None


OPENER = urllib.request.build_opener(NoRedirect)


def http_post(url: str, body: bytes, headers: dict[str, str]):
    request = urllib.request.Request(url, data=body, headers={"User-Agent": "renovate-undo", **headers})
    try:
        with OPENER.open(request, timeout=60) as response:
            return json.loads(response.read() or b"null")
    except urllib.error.HTTPError as error:
        raise RuntimeError(f"POST failed with HTTP {error.code}") from error


def send_ntfy(title: str, body: str, priority: str) -> None:
    headers = {"Title": title, "Priority": priority, "Tags": "leftwards_arrow_with_hook"}
    if token := os.environ.get("NTFY_TOKEN"):
        headers["Authorization"] = f"Bearer {token}"
    http_post(os.environ["NTFY_URL"], body.encode(), headers)


def failed_stages(update: dict) -> list[str]:
    return [log["stage"] for log in update["logs"] if not log["success"]]


def deployed_commit(update: dict) -> str | None:
    for log in update["logs"]:
        if log["stage"] == "Latest Commit" and (match := COMMIT_HASH.search(re.sub(r"<[^>]*>", "", log["stdout"]))):
            return match.group(1)
    return None


def file_contents(files: list[dict] | None, path: str) -> str | None:
    return next((item["contents"] for item in files or [] if item["path"] == path), None)


class Undo:
    def __init__(self, git, github, komodo, state_file: Path, apply: bool, notify=send_ntfy, sleep=time.sleep, clock=time.time):
        self.git, self.github, self.komodo = git, github, komodo
        self.state_file, self.apply = state_file, apply
        self.send, self.sleep, self.clock = notify, sleep, clock
        self.state = {"commits": {}, "outbox": [], "failures": 0}
        if state_file.exists():
            self.state.update(json.loads(state_file.read_text()))

    # State and messages

    def save(self) -> None:
        if self.apply:
            temporary = self.state_file.with_suffix(".tmp")
            temporary.write_text(json.dumps(self.state, indent=2))
            temporary.replace(self.state_file)

    def settle(self, sha: str, result: str) -> None:
        self.state["commits"][sha] = {"result": result, "at": int(self.clock())}
        print(f"{sha[:7]}: {result}")
        self.save()

    def notify(self, title: str, body: str, priority: str = "4") -> None:
        print(f"notify: {title}: {body}")
        if self.apply:
            self.state["outbox"].append([title, body, priority])
            self.save()
            self.flush()

    def flush(self) -> None:
        while self.apply and self.state["outbox"]:
            try:
                self.send(*self.state["outbox"][0])
            except Exception as error:
                print(f"ntfy failed, kept for the next run: {error}", file=sys.stderr)
                return
            self.state["outbox"].pop(0)
            self.save()

    # One pass

    def run(self) -> None:
        self.flush()
        self.git.fetch()
        listing = self.git.show("main", LIST_FILE)
        if listing is None:
            raise RuntimeError(f"{LIST_FILE} is missing on main")
        stacks = tomllib.loads(listing)["stacks"]
        recent = self.git.recent_commits()
        self.state["commits"] = {
            sha: entry for sha, entry in self.state["commits"].items()
            if "result" not in entry or sha in {commit for commit, _ in recent}
        }
        for sha, committed in recent:
            if "result" in self.state["commits"].get(sha, {}):
                continue
            patch = self.patch_from(sha, committed, stacks)
            if patch is None:
                self.settle(sha, "ignored")
                continue
            if not self.github.is_renovate_merge(sha):
                # GitHub links a fresh merge to its pull request with a delay.
                if self.clock() > committed + LINK_WAIT:
                    self.settle(sha, "ignored")
                continue
            self.handle(patch)

    def patch_from(self, sha: str, committed: int, stacks: list[str]) -> Patch | None:
        """Return the update if the commit does nothing but raise one image of a listed stack by a patch version."""
        changed = self.git.run("diff", "--name-status", "--no-renames", f"{sha}^", sha).splitlines()
        if len(changed) != 1 or not changed[0].startswith("M\t"):
            return None
        path = changed[0].split("\t", 1)[1]
        stack = next((name for name in stacks if path.startswith(f"services/{name}/")), None)
        definition = self.git.show(sha, f"services/{stack}/stack.toml") if stack else None
        if definition is None:
            return None
        entries = [item for item in tomllib.loads(definition)["stack"] if item["name"] == stack]
        files = entries[0]["config"]["file_paths"] if entries else []
        if len(files) != 1 or str(Path(entries[0]["config"].get("run_directory", "."), files[0])) != path:
            return None

        diff = self.git.run("diff", "--unified=0", "--no-color", "--no-ext-diff", f"{sha}^", sha, "--", path)
        lines = diff[diff.index("\n@@"):].splitlines()[1:]
        body = [line for line in lines if not line.startswith("@@")]
        if len(body) != 2 or body[0][0] != "-" or body[1][0] != "+":
            return None
        old, new = IMAGE.fullmatch(body[0][1:]), IMAGE.fullmatch(body[1][1:])
        if not old or not new or old.group("name", "v", "major", "minor") != new.group("name", "v", "major", "minor"):
            return None
        if int(new["patch"]) <= int(old["patch"]):
            return None
        return Patch(sha, committed, stack, path, files[0], *(m.group().split("image:")[1].strip() for m in (old, new)))

    def handle(self, patch: Patch) -> None:
        if "attempts" not in self.state["commits"].get(patch.sha, {}):
            stack_id = self.komodo.read("GetStack", stack=patch.stack)["_id"]["$oid"]
            deploy = self.wait_for_deploy(patch, stack_id)
            if deploy is None:
                if self.apply:
                    self.settle(patch.sha, "not deployed")
                    self.notify(f"{patch.stack} {patch.new_version} not deployed",
                                "The update was merged but Komodo has not finished a deploy of it in 30 minutes. It is no longer watched.")
                else:
                    print(f"{patch.sha[:7]}: {patch.stack} {patch.new_version} has no finished deploy yet")
                return
            if deploy["success"]:
                self.settle(patch.sha, f"{patch.stack} {patch.new_version} deployed")
                return
            if reason := self.reason_not_to_undo(patch, deploy):
                self.settle(patch.sha, f"not undone: {reason}")
                self.notify(f"{patch.stack} {patch.new_version} failed, not undone", f"{reason} Check the stack by hand.", "5")
                return
            if not self.apply:
                print(f"{patch.sha[:7]}: would undo {patch.stack} {patch.new_version} to {patch.old_version}")
                return
            self.state["commits"][patch.sha] = {"attempts": 0}

        if not self.apply:
            print(f"{patch.sha[:7]}: an undo of {patch.stack} is in progress")
            return
        entry = self.state["commits"][patch.sha]
        entry["attempts"] += 1
        self.save()
        try:
            if entry["attempts"] > MAX_ATTEMPTS:
                raise UndoFailed(f"It was interrupted {MAX_ATTEMPTS} times.")
            self.restore_in_git(patch)
            self.redeploy(patch)
        except UndoFailed as error:
            self.settle(patch.sha, f"undo failed: {error}")
            self.notify(f"{patch.stack}: UNDO FAILED",
                        f"{patch.new_version} failed to deploy and going back to {patch.old_version} did not work. {error} It will not be tried again.", "5")
            return
        self.settle(patch.sha, f"undone, {patch.stack} runs {patch.old_version}")
        self.notify(f"{patch.stack} {patch.new_version} undone",
                    f"The deploy failed, so {patch.old_version} is restored in git and is running healthy again.")

    def wait_for_deploy(self, patch: Patch, stack_id: str) -> dict | None:
        """Return the newest finished deploy that includes the commit."""
        deadline = max(patch.committed + DEPLOY_WAIT, self.clock() + 600)
        while True:
            deploys = self.komodo.deploys_since(stack_id, patch.committed)
            if deploys and all(item["status"] == "Complete" for item in deploys):
                update = self.komodo.read("GetUpdate", id=deploys[0]["id"])
                commit = deployed_commit(update)
                if commit is None and not update["success"]:
                    return update
                if commit and self.git.contains(commit, patch.sha):
                    return update
            if not self.apply or self.clock() > deadline:
                return None
            self.sleep(20)
            self.git.fetch()

    def reason_not_to_undo(self, patch: Patch, deploy: dict) -> str | None:
        stages = failed_stages(deploy)
        if stages != ["Compose Up"]:
            return f"The deploy failed at {', '.join(stages) or 'an unknown step'}, not while starting the new version."
        self.git.fetch()
        if self.git.show("main", patch.compose_path) != self.git.show(patch.sha, patch.compose_path):
            return "The Compose file on main has changed since."
        info = self.komodo.read("GetStack", stack=patch.stack)["info"]
        if file_contents(info["deployed_contents"], patch.komodo_path) != self.git.show(f"{patch.sha}^", patch.compose_path):
            return "The version before this update is not the one Komodo last deployed successfully."
        return None

    def restore_in_git(self, patch: Patch) -> None:
        pull = self.github.undo_pull(patch.branch)
        if pull is None:
            self.require_main_unchanged(patch)
            title = f"Undo {patch.stack} {patch.new_version}"
            body = (f"The deploy of {patch.new_version} failed, so this restores {patch.old_version}.\n"
                    f"It reverts only the image line that {patch.sha[:7]} changed.\n"
                    "Opened and merged by `scripts/undo` in `homelab-infra`.")
            self.git.push_restore(patch, f"{title}\n\n{body}\n")
            pull = self.github.api("POST", "pulls", title=title, body=body, head=patch.branch, base="main")
        if pull.get("merged_at"):
            return
        if pull["state"] != "open":
            raise UndoFailed(f"Pull request {pull['number']} was closed without merging.")

        head, deadline = pull["head"]["sha"], self.clock() + CHECK_WAIT
        while (conclusion := self.github.check_conclusion(head)) is None:
            if self.clock() > deadline:
                raise UndoFailed(f"The {REQUIRED_CHECK} check on pull request {pull['number']} did not finish.")
            self.sleep(10)
        if conclusion != "success":
            raise UndoFailed(f"The {REQUIRED_CHECK} check on pull request {pull['number']} ended as {conclusion}.")
        self.require_main_unchanged(patch)
        for attempt in range(3):
            try:
                self.github.api("PUT", f"pulls/{pull['number']}/merge", merge_method="squash", sha=head)
                break
            except RuntimeError as error:
                if self.github.undo_pull(patch.branch).get("merged_at"):
                    break
                if attempt == 2:
                    raise UndoFailed(f"Pull request {pull['number']} could not be merged.") from error
                self.sleep(20)
        try:
            self.github.api("DELETE", f"git/refs/heads/{patch.branch}")
        except RuntimeError as error:
            print(error, file=sys.stderr)

    def require_main_unchanged(self, patch: Patch) -> None:
        self.git.fetch()
        if self.git.show("main", patch.compose_path) != self.git.show(patch.sha, patch.compose_path):
            raise UndoFailed("The Compose file on main changed during the undo.")

    def redeploy(self, patch: Patch) -> None:
        """Run a full deploy: DeployStackIfChanged sees no difference after a revert and leaves the broken container."""
        self.git.fetch()
        restored = self.git.show(f"{patch.sha}^", patch.compose_path)
        if self.git.show("main", patch.compose_path) != restored:
            raise UndoFailed("The previous version is not on main after the merge.")
        for attempt in range(5):
            update = self.finished(self.komodo.deploy(patch.stack))
            if update["success"]:
                break
            if "Compose Up" in failed_stages(update) or attempt == 4:
                raise UndoFailed(f"The deploy of {patch.old_version} failed at {', '.join(failed_stages(update))}.")
            self.sleep(30)

        info = self.komodo.read("GetStack", stack=patch.stack)["info"]
        if file_contents(info["deployed_contents"], patch.komodo_path) != restored:
            raise UndoFailed("Komodo deployed something other than the restored version.")
        for _ in range(6):
            services = self.komodo.read("ListStackServices", stack=patch.stack)
            containers = [service.get("container") or {} for service in services]
            if containers and all(
                item.get("state") == "running" and item.get("health") == "healthy" for item in containers
            ) and patch.old_image.split("@")[0] in {(item.get("image") or "").split("@")[0] for item in containers}:
                return
            self.sleep(15)
        raise UndoFailed(f"The container is not healthy on {patch.old_version}.")

    def finished(self, update_id: str) -> dict:
        deadline = self.clock() + DEPLOY_WAIT
        while (update := self.komodo.read("GetUpdate", id=update_id))["status"] != "Complete":
            if self.clock() > deadline:
                raise UndoFailed("The deploy of the previous version did not finish.")
            self.sleep(10)
        return update


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="act on a failed update; without it only report")
    parser.add_argument("--repo", default="brumi1024/komodo-app-stacks")
    args = parser.parse_args()
    if args.apply and not os.environ.get("NTFY_URL"):
        parser.error("--apply needs NTFY_URL")

    state_dir = Path(os.environ.get("UNDO_STATE_DIR", Path.home() / ".local/state/renovate-undo"))
    state_dir.mkdir(parents=True, exist_ok=True)
    with open(state_dir / "lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("another run is active")
            return 0
        git = Git(state_dir / "repo.git", f"https://github.com/{args.repo}.git")
        undo = Undo(git, GitHub(args.repo), Komodo(), state_dir / "state.json", args.apply)
        try:
            undo.run()
        except Exception as error:
            print(f"run failed: {error}", file=sys.stderr)
            undo.state["failures"] += 1
            undo.save()
            if undo.state["failures"] == ALERT_AFTER_FAILURES:
                undo.notify("Renovate undo is not working", f"{ALERT_AFTER_FAILURES} runs in a row failed, so a bad update would stay in place. Last error: {error}")
            return 1
        undo.state["failures"] = 0
        undo.save()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
