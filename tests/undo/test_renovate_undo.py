"""Hermetic tests: real Git repositories, with GitHub and Komodo faked at the request level."""

import contextlib
import http.server
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts/undo"))
import renovate_undo as ru  # noqa: E402

REPO = "owner/stacks"
IMAGES = {"tautulli": "ghcr.io/tautulli/tautulli:v2.19.2", "evcc": "evcc/evcc:0.321.1", "forgejo": "forgejo/forgejo:17.0.3"}


def compose(stack, image, extra=""):
    return f"services:\n  {stack}:\n    image: {image}\n    container_name: {stack}\n{extra}"


class World:
    """An origin repository, its pull requests, and a Komodo that follows main."""

    def __init__(self, root: Path):
        self.origin, self.work = root / "origin.git", root / "work"
        self.now, self.bad, self.bad_from = time.time(), set(), {}
        self.pulls, self.updates, self.calls = [], [], []
        self.containers, self.deployed, self.sent = {}, {}, []
        self.check, self.fail_stage, self.on_merge = "success", None, None
        if self.origin.exists():
            self.git("remote", "set-url", "origin", str(self.origin))
            self.deployed = {stack: self.main_file(stack) for stack in IMAGES}
            self.containers = {stack: (image, "healthy") for stack, image in IMAGES.items()}
            return
        self.git("init", "-q", "--bare", "-b", "main", str(self.origin), cwd=root)
        self.git("clone", "-q", str(self.origin), str(self.work), cwd=root)
        files = {"undo-stacks.toml": 'stacks = ["tautulli", "evcc"]\n'}
        for stack, image in IMAGES.items():
            files[f"services/{stack}/docker-compose.yaml"] = compose(stack, image)
            files[f"services/{stack}/stack.toml"] = (
                f'[[stack]]\nname = "{stack}"\n[stack.config]\nrun_directory = "services/{stack}"\nfile_paths = ["docker-compose.yaml"]\n')
        old = {"GIT_COMMITTER_DATE": f"{int(self.now) - 10 * 86400} +0000"}
        self.commit(files, "Start", env=old)

    def git(self, *args, cwd=None, env=None, data=None):
        return subprocess.run(["git", *args], cwd=cwd or self.work, env={**os.environ, **(env or {})}, input=data,
                              check=True, capture_output=True, text=True).stdout.strip()

    def commit(self, files, message, renovate=False, env=None):
        self.git("pull", "-q", "origin", "main") if self.git("ls-remote", "origin") else None
        for path, text in files.items():
            (self.work / path).parent.mkdir(parents=True, exist_ok=True)
            (self.work / path).write_text(text)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message, env=env)
        self.git("push", "-q", "origin", "HEAD:main")
        sha = self.git("rev-parse", "HEAD")
        if renovate:
            self.pulls.append({"number": len(self.pulls) + 1, "merge_commit_sha": sha, "merged_at": "x", "state": "closed",
                               "user": {"login": "renovate[bot]", "type": "Bot"},
                               "head": {"ref": "renovate/x", "sha": "x", "repo": {"full_name": REPO}}})
        return sha

    def bump(self, stack, image, renovate=True, extra=""):
        return self.commit({f"services/{stack}/docker-compose.yaml": compose(stack, image, extra)}, f"Update {stack}", renovate)

    def main_file(self, stack):
        return self.git("show", f"main:services/{stack}/docker-compose.yaml", cwd=self.origin) + "\n"

    def image(self, stack):
        return self.main_file(stack).split("image: ")[1].split("\n")[0]

    # Komodo

    def follow_main(self):
        for stack in IMAGES:
            if self.deployed.get(stack) == self.main_file(stack):
                self.record(stack, True, no_op=True)
            else:
                self.compose_up(stack)

    def compose_up(self, stack):
        image, failure = self.image(stack), self.fail_stage
        if failure is None:
            healthy = image not in self.bad
            self.containers[stack] = (image, "healthy" if healthy else "unhealthy")
            failure = None if healthy else "Compose Up"
        if failure is None:
            self.deployed[stack] = self.main_file(stack)
        return self.record(stack, failure is None, stage=failure or "Compose Up")

    def record(self, stack, success, no_op=False, stage="Compose Up"):
        head = self.git("rev-parse", "--short", "main", cwd=self.origin)
        logs = [{"stage": "Latest Commit", "success": True, "stdout": f'<span style="x">hash:</span> <span>{head}</span>\nmessage: m'},
                {"stage": stage, "success": success, "stdout": ""}]
        self.updates.insert(0, {"id": str(len(self.updates)), "stack": stack, "success": success, "no_op": no_op,
                                "status": "Complete", "start_ts": int(self.now * 1000) + 1000, "logs": logs})
        return self.updates[0]["id"]

    def komodo(self, endpoint, kind, params):
        self.calls.append((kind, params.get("stack")))
        if kind == "GetStack":
            files = [{"path": "docker-compose.yaml", "contents": self.deployed[params["stack"]]}]
            return {"_id": {"$oid": params["stack"]}, "info": {"deployed_contents": files}}
        if kind == "ListUpdates":
            query = params["query"]
            return {"updates": [u for u in self.updates if u["stack"] == query["target.id"] and not u["no_op"]
                                and u["start_ts"] >= query["start_ts"]["$gte"]]}
        if kind == "GetUpdate":
            return next(u for u in self.updates if u["id"] == params["id"])
        if kind == "ListStackServices":
            image, health = self.containers[params["stack"]]
            return [{"container": {"state": "running", "health": health, "image": image}}]
        if kind == "DeployStack":
            return {"_id": {"$oid": self.compose_up(params["stack"])}}
        raise AssertionError(kind)

    # GitHub

    def github(self, method, path, **fields):
        self.calls.append((method, path))
        if path.endswith("/pulls"):
            return [p for p in self.pulls if p["merge_commit_sha"] == path.split("/")[1]]
        if path.startswith("pulls?"):
            return [p for p in self.pulls if p["head"]["ref"] == path.split(":", 1)[1]]
        if "check-runs" in path:
            return {"check_runs": [{"id": 1, "status": "completed", "conclusion": self.check}]}
        if (method, path) == ("POST", "pulls"):
            head = self.git("rev-parse", fields["head"], cwd=self.origin)
            self.pulls.append({"number": len(self.pulls) + 1, "state": "open", "merged_at": None, "merge_commit_sha": None,
                               "title": fields["title"], "user": {"login": "owner", "type": "User"},
                               "head": {"ref": fields["head"], "sha": head, "repo": {"full_name": REPO}}})
            return self.pulls[-1]
        if method == "PUT":
            pull = self.pulls[int(path.split("/")[1]) - 1]
            assert fields["sha"] == pull["head"]["sha"]
            merged = self.git("commit-tree", f"{fields['sha']}^{{tree}}", "-p", "main", "-m", pull["title"], cwd=self.origin)
            self.git("update-ref", "refs/heads/main", merged, cwd=self.origin)
            pull.update(state="closed", merged_at="x", merge_commit_sha=merged)
            self.follow_main()
            if self.on_merge:
                self.on_merge()
            return {}
        if method == "DELETE":
            self.git("update-ref", "-d", path.removeprefix("git/"), cwd=self.origin)
            return None
        raise AssertionError((method, path))

    def undo_pulls(self):
        return [p for p in self.pulls if p["head"]["ref"].startswith("undo/")]


class UndoTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        identity = {f"GIT_{role}_{key}": value for role in ("AUTHOR", "COMMITTER") for key, value in (("NAME", "t"), ("EMAIL", "t@example.com"))}
        environment = mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null", **identity})
        environment.start()
        cls.addClassCleanup(environment.stop)
        template = tempfile.TemporaryDirectory()
        cls.addClassCleanup(template.cleanup)
        cls.template = Path(template.name)
        World(cls.template)

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        shutil.copytree(self.template, self.root, dirs_exist_ok=True)
        self.world = World(self.root)

    def run_undo(self, apply=True, before_sleep=None):
        world = self.world

        def sleep(seconds):
            world.now += seconds
            if before_sleep:
                before_sleep()

        github, komodo = ru.GitHub(REPO), ru.Komodo()
        github.api, komodo.request = world.github, world.komodo
        undo = ru.Undo(ru.Git(self.root / "clone.git", str(world.origin)), github, komodo, self.root / "state.json", apply,
                       notify=lambda *message: world.sent.append(message), sleep=sleep, clock=lambda: world.now)
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            undo.run()
        return undo

    def deploys(self):
        return [stack for kind, stack in self.world.calls if kind == "DeployStack"]

    def results(self):
        return {sha: entry.get("result") for sha, entry in json.loads((self.root / "state.json").read_text())["commits"].items()}

    def test_failed_update_is_undone_and_running_again(self):
        world = self.world
        world.bad = {"ghcr.io/tautulli/tautulli:v2.19.3"}
        world.bump("tautulli", "ghcr.io/tautulli/tautulli:v2.19.3")
        world.follow_main()
        self.run_undo()
        self.assertEqual(world.image("tautulli"), IMAGES["tautulli"])
        self.assertEqual(world.containers["tautulli"], (IMAGES["tautulli"], "healthy"))
        self.assertEqual(self.deploys(), ["tautulli"])
        self.assertEqual([title for title, *_ in world.sent], ["tautulli v2.19.3 undone"])
        self.assertNotIn("undo/", world.git("branch", "--list", cwd=world.origin))
        before = len(world.calls)
        self.run_undo()
        self.assertFalse({"DeployStack", "POST", "PUT"} & {kind for kind, _ in world.calls[before:]})
        self.assertEqual(len(world.sent), 1)

    def test_revert_alone_leaves_the_broken_container(self):
        world = self.world
        world.bad = {"ghcr.io/tautulli/tautulli:v2.19.3"}
        world.bump("tautulli", "ghcr.io/tautulli/tautulli:v2.19.3")
        world.follow_main()
        world.bump("tautulli", IMAGES["tautulli"], renovate=False)
        world.follow_main()
        self.assertTrue(world.updates[len(IMAGES) - 1]["no_op"])
        self.assertEqual(world.containers["tautulli"][1], "unhealthy")

    def test_failed_undo_is_reported_once_and_never_repeated(self):
        world = self.world
        world.bad = {"ghcr.io/tautulli/tautulli:v2.19.3", IMAGES["tautulli"]}
        world.bump("tautulli", "ghcr.io/tautulli/tautulli:v2.19.3")
        world.follow_main()
        self.run_undo()
        self.run_undo()
        self.assertEqual(self.deploys(), ["tautulli"])
        self.assertEqual([title for title, *_ in world.sent], ["tautulli: UNDO FAILED"])
        self.assertEqual(len(world.undo_pulls()), 1)

    def test_failed_check_stops_before_the_merge(self):
        world = self.world
        world.bad, world.check = {"ghcr.io/tautulli/tautulli:v2.19.3"}, "failure"
        world.bump("tautulli", "ghcr.io/tautulli/tautulli:v2.19.3")
        world.follow_main()
        self.run_undo()
        self.assertEqual(world.image("tautulli"), "ghcr.io/tautulli/tautulli:v2.19.3")
        self.assertEqual(self.deploys(), [])
        self.assertIn("UNDO FAILED", world.sent[0][0])

    def test_human_changes_are_left_alone(self):
        world = self.world
        bad = "ghcr.io/tautulli/tautulli:v2.19.3"
        world.bad = {bad, IMAGES["tautulli"]}
        world.bump("tautulli", bad, renovate=False)
        world.bump("tautulli", bad, extra="    healthcheck: {}\n")
        world.follow_main()
        world.now += ru.LINK_WAIT + 60
        self.run_undo()
        self.assertEqual((world.undo_pulls(), self.deploys(), world.sent), ([], [], []))
        self.assertEqual(set(self.results().values()), {"ignored"})

    def test_merge_not_yet_linked_to_its_pull_request_is_looked_at_again(self):
        world = self.world
        world.bad = {"ghcr.io/tautulli/tautulli:v2.19.3"}
        world.bump("tautulli", "ghcr.io/tautulli/tautulli:v2.19.3")
        world.follow_main()
        linked, world.pulls = world.pulls, []
        self.run_undo()
        self.assertEqual(self.deploys(), [])
        world.pulls = linked
        self.run_undo()
        self.assertEqual(self.deploys(), ["tautulli"])

    def test_push_with_several_stacks_undoes_only_the_failed_patch(self):
        world = self.world
        world.bad = {"ghcr.io/tautulli/tautulli:v2.19.3", "forgejo/forgejo:17.0.4"}
        world.bump("tautulli", "ghcr.io/tautulli/tautulli:v2.19.3")
        world.bump("evcc", "evcc/evcc:0.321.2")
        world.bump("forgejo", "forgejo/forgejo:17.0.4")
        world.follow_main()
        self.run_undo()
        self.assertEqual(self.deploys(), ["tautulli"])
        self.assertEqual([world.image(name) for name in IMAGES], [IMAGES["tautulli"], "evcc/evcc:0.321.2", "forgejo/forgejo:17.0.4"])

    def test_two_failed_patches_are_both_undone(self):
        world = self.world
        world.bad = {"ghcr.io/tautulli/tautulli:v2.19.3", "evcc/evcc:0.321.2"}
        world.bump("tautulli", "ghcr.io/tautulli/tautulli:v2.19.3")
        world.bump("evcc", "evcc/evcc:0.321.2")
        world.follow_main()
        self.run_undo()
        self.assertEqual(self.deploys(), ["tautulli", "evcc"])
        self.assertEqual({health for _, health in world.containers.values()}, {"healthy"})

    def test_only_a_single_stack_patch_qualifies(self):
        world = self.world
        for image in ("ghcr.io/tautulli/tautulli:v2.20.0", "ghcr.io/tautulli/tautulli:v3.0.1", "ghcr.io/other/tautulli:v3.0.2"):
            world.bump("tautulli", image)
        world.commit({"services/tautulli/docker-compose.yaml": compose("tautulli", "ghcr.io/other/tautulli:v3.0.3"),
                      "services/evcc/docker-compose.yaml": compose("evcc", "evcc/evcc:0.321.2")}, "Group", renovate=True)
        self.run_undo()
        self.assertEqual(set(self.results().values()), {"ignored"})
        self.assertFalse([kind for kind, _ in world.calls if kind == "GetStack"])

    def test_failure_before_the_container_starts_is_not_undone(self):
        world = self.world
        world.fail_stage = "Compose Pull"
        world.bump("tautulli", "ghcr.io/tautulli/tautulli:v2.19.3")
        world.follow_main()
        self.run_undo()
        self.assertEqual(world.undo_pulls(), [])
        self.assertIn("not undone", world.sent[0][0])

    def test_previous_version_must_be_the_last_successful_deploy(self):
        world = self.world
        world.bad = {"ghcr.io/tautulli/tautulli:v2.19.3", "ghcr.io/tautulli/tautulli:v2.19.4"}
        world.bump("tautulli", "ghcr.io/tautulli/tautulli:v2.19.3")
        world.bump("tautulli", "ghcr.io/tautulli/tautulli:v2.19.4")
        world.follow_main()
        self.run_undo()
        self.assertEqual(world.undo_pulls(), [])
        self.assertEqual(len(world.sent), 2)

    def test_waits_for_the_deploy_and_reports_when_none_comes(self):
        world = self.world
        world.bad = {"ghcr.io/tautulli/tautulli:v2.19.3"}
        world.bump("tautulli", "ghcr.io/tautulli/tautulli:v2.19.3")
        pending = [world.follow_main]
        self.run_undo(before_sleep=lambda: pending and pending.pop()())
        self.assertIn("undone", world.sent[0][0])
        world.bump("evcc", "evcc/evcc:0.321.2")
        self.run_undo()
        self.assertIn("not deployed", world.sent[1][0])

    def test_interrupted_undo_resumes_after_the_merge(self):
        world = self.world
        world.bad = {"ghcr.io/tautulli/tautulli:v2.19.3"}
        world.bump("tautulli", "ghcr.io/tautulli/tautulli:v2.19.3")
        world.follow_main()

        def crash():
            raise KeyboardInterrupt

        world.on_merge = crash
        with self.assertRaises(KeyboardInterrupt):
            self.run_undo()
        self.assertEqual(world.containers["tautulli"][1], "unhealthy")
        world.on_merge = None
        self.run_undo()
        self.assertEqual(len(world.undo_pulls()), 1)
        self.assertEqual(world.containers["tautulli"], (IMAGES["tautulli"], "healthy"))

    def test_without_apply_nothing_changes(self):
        world = self.world
        world.bad = {"ghcr.io/tautulli/tautulli:v2.19.3"}
        world.bump("tautulli", "ghcr.io/tautulli/tautulli:v2.19.3")
        world.follow_main()
        self.run_undo(apply=False)
        self.assertFalse({"DeployStack", "POST", "PUT"} & {kind for kind, _ in world.calls})
        self.assertFalse((self.root / "state.json").exists())
        self.assertEqual(world.sent, [])

    def test_unsent_notification_is_kept(self):
        world = self.world
        world.fail_stage = "Compose Pull"
        world.bump("tautulli", "ghcr.io/tautulli/tautulli:v2.19.3")
        world.follow_main()
        delivered, world.sent = world.sent, None
        self.run_undo()
        world.sent = delivered
        self.run_undo()
        self.assertEqual(len(world.sent), 1)



class Redirect(unittest.TestCase):
    def test_a_token_follows_no_redirect(self):
        seen = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                seen.append(self.path)
                self.send_response(302)
                self.send_header("Location", "/elsewhere")
                self.end_headers()

            do_GET = do_POST

            def log_message(self, *_):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        with self.assertRaises(RuntimeError):
            ru.http_post(f"http://127.0.0.1:{server.server_port}/t", b"x", {"Authorization": "Bearer tk"})
        self.assertEqual(["/t"], seen)


if __name__ == "__main__":
    unittest.main()
