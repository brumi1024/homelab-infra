"""Hermetic tests: real Git repositories, with Forgejo's API and hactl faked at the request level."""

import contextlib
import fcntl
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
from concurrent.futures import ProcessPoolExecutor
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts/deploy"))
import merge_deploy as md  # noqa: E402

OWNER, AGENT = "owner", "robot"
QUIET_GIT = {
    "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull, "GIT_AUTHOR_NAME": "t", "GIT_COMMITTER_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_EMAIL": "t@example.com",
    "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "maintenance.auto", "GIT_CONFIG_VALUE_0": "false",
}
CONFIG = "instances/home/configuration.yaml"


class World:
    """An origin with pull requests, a Forgejo that answers like version 17, and hosts that hactl deploys to."""

    @staticmethod
    def template(root: Path):
        """Lay out the repositories once; the relative addresses survive a copy."""
        world = World(root, "")
        world.git("init", "-q", "--bare", "-b", "main", "origin.git", cwd=root)
        world.git("clone", "-q", "origin.git", "work", cwd=root)
        world.git("checkout", "-q", "-b", "main")
        world.commit({CONFIG: "a: 1\n", "tools/hactl/cli.py": "1\n", "hactl": "#!/bin/sh\n", ".gitignore": "secrets.yaml\n"})
        world.git("push", "-q", "origin", "main")
        world.git("clone", "-q", "origin.git", "checkout", cwd=root)
        for name in ("work", "checkout"):
            world.git("remote", "set-url", "origin", "../origin.git", cwd=root / name)

    def __init__(self, root: Path, start: str):
        self.origin, self.work, self.start = root / "origin.git", root / "work", start
        self.pulls, self.timelines, self.runs = {}, {}, []
        self.labels = [{"id": 7, "name": md.LABEL}, {"id": 8, "name": "bug"}]
        self.protected, self.event_id, self.on_call = True, 0, None
        self.seconds, self.frozen = 1_800_000_000, False
        self.calls, self.answers, self.on_apply, self.on_hactl, self.probes = [], {}, None, None, 0
        self.hosts = {"home": start, "cabin": start}

    def git(self, *args, cwd=None):
        return subprocess.run(["git", *args], cwd=cwd or self.work, check=True, capture_output=True, text=True).stdout.strip()

    def commit(self, files, message="Change"):
        for path, text in files.items():
            (self.work / path).parent.mkdir(parents=True, exist_ok=True)
            (self.work / path).write_text(text)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)
        return self.git("rev-parse", "HEAD")

    # Forgejo, as a person or an agent uses it

    def now(self):
        self.seconds += not self.frozen
        return datetime.fromtimestamp(self.seconds, UTC).isoformat().replace("+00:00", "Z")

    def event(self, number, kind, user, body="", label=None):
        self.event_id += 1
        self.timelines[number].append({"id": self.event_id, "type": kind, "user": {"login": user}, "body": body, "label": label,
                                       "created_at": self.now()})

    def label(self, number, user=OWNER, add=True, label=None):
        self.event(number, "label", user, "1" if add else "", label or self.labels[0])

    def check(self, sha, status="success", **changes):
        self.runs.append({"id": len(self.runs) + 1, "commit_sha": sha, "event": "push", "workflow_id": "validate.yml",
                          "prettyref": "main", "status": status, "created": self.now(), **changes})

    def check_pull(self, number):
        self.check(self.git("rev-parse", f"topic-{number}"), event="pull_request", prettyref=f"#{number}")

    def open(self, files=None):
        number = len(self.pulls) + 1
        self.timelines[number] = []
        self.git("checkout", "-q", "-B", f"topic-{number}", "main")
        self.pulls[number] = {"number": number, "merged": False, "merge_commit_sha": None, "merged_by": None, "base": {"ref": "main"},
                              "html_url": f"https://git.example.com/o/r/pulls/{number}"}
        self.commit(files or {CONFIG: f"a: {number + 1}\n"})
        self.git("push", "-q", "--force", "origin", f"HEAD:refs/pull/{number}/head")
        self.check_pull(number)
        return number

    def push(self, number, user=AGENT, force=False, silent=False, check=True, files=None):
        """Push another commit; a silent one leaves no entry, as when Forgejo takes it along with a reopening."""
        self.git("checkout", "-q", f"topic-{number}")
        old = self.git("rev-parse", "HEAD")
        if force:
            self.git("reset", "-q", "--hard", "HEAD^")
        new = self.commit(files or {f"instances/home/pushed-{self.event_id}.yaml": "1\n"})
        self.git("push", "-q", "--force", "origin", f"HEAD:refs/pull/{number}/head")
        if not silent:
            self.event(number, "pull_push", user, json.dumps({"is_force_push": force, "commit_ids": [old, new] if force else [new]}))
        if check:
            self.check_pull(number)
        return new

    def merge(self, number, user=OWNER, style="merge"):
        self.git("checkout", "-q", "main")
        if style == "squash":
            self.git("merge", "-q", "--squash", f"topic-{number}")
            self.git("commit", "-q", "-m", "Squash")
        elif style == "rebase":
            self.git("checkout", "-q", "-B", "rebased", f"topic-{number}")
            self.git("rebase", "-q", "main")
            self.git("checkout", "-q", "main")
            self.git("merge", "-q", "--ff-only", "rebased")
        elif style == "fast-forward":
            self.git("merge", "-q", "--ff-only", f"topic-{number}")
        else:
            self.git("merge", "-q", "--no-ff", "-m", "Merge", f"topic-{number}")
        sha = self.git("rev-parse", "HEAD")
        self.git("push", "-q", "origin", "main")
        self.pulls[number].update(merged=True, merge_commit_sha=sha, merged_by={"login": user})
        self.event(number, "merge_pull", user)
        self.check(sha)
        return sha

    def approved(self, files=None):
        number = self.open(files)
        sha = self.merge(number)
        self.label(number)
        return sha

    def labelled(self, files=None):
        """Merge a pull request that the owner labelled before."""
        number = self.open(files)
        self.label(number)
        return self.merge(number)

    def direct(self, files, link=None, submodule=None, mode=None):
        self.git("checkout", "-q", "main")
        if link:
            (self.work / link).parent.mkdir(parents=True, exist_ok=True)
            (self.work / link).symlink_to("../secrets.yaml")
        if submodule:
            self.git("update-index", "--add", "--cacheinfo", f"160000,{self.start},{submodule}")
            (self.work / submodule).mkdir(parents=True)
        if mode:
            (self.work / mode).chmod(0o755)
        sha = self.commit(files)
        self.git("push", "-q", "origin", "main")
        self.check(sha)
        return sha

    # Forgejo's API

    def labels_of(self, number):
        last = {event["label"]["id"]: event for event in self.timelines[number] if event["type"] == "label"}
        return [event["label"] for event in last.values() if event["body"] == "1"]

    def get(self, path, page=None, limit=50, **query):
        if self.on_call:
            self.on_call(path)
        cut = slice(None) if page is None else slice(page - 1, page)
        if path == "branches/main":
            return {"protected": self.protected}
        if path == "pulls":
            return [{**pull, "labels": self.labels_of(number)} for number, pull in self.pulls.items()
                    if query["state"] == "all" or pull["merged"]][cut]
        if path == "labels":
            return self.labels[cut]
        if path == "actions/runs":
            return {"workflow_runs": self.runs[cut] or None}
        if path.startswith("issues/"):
            return self.timelines[int(path.split("/")[1])][cut] or None
        raise AssertionError(path)

    def pages(self, path, key=None, **query):
        return md.Forgejo.pages(self, path, key, **query)

    # hactl

    def hactl(self, checkout, instance, sha, since, apply):
        at = self.git("rev-parse", "HEAD", cwd=checkout)
        if self.on_hactl:
            self.on_hactl(sha, apply)
        previous = self.hosts[instance]
        result = {"instance": instance, "ref": sha, "since": since, "previous": previous, "reasons": [], "deletions": [],
                  "restarts": [], "commits": [], "pushed": False}
        if since == md.NO_COMMIT:
            assert sha == at
            self.probes += 1
        else:
            assert at == since, "the checkout is not at the commit that the host records"
            self.calls.append((instance, sha, "apply" if apply else "preview"))
        same = since != md.NO_COMMIT and not subprocess.run(["git", "diff", "--quiet", since, sha, "--", "instances"], cwd=checkout).returncode
        if previous != since:
            code, change = 3, {"state": "refused", "reasons": [f"the host records {previous}"]}
        elif not same and (instance, apply) not in self.answers and subprocess.run(["git", "diff", "--quiet", at, sha, "--", "tools"], cwd=checkout).returncode:
            code, change = 3, {"state": "refused", "reasons": ["it changes tools"]}
        else:
            code, change = 0, {"state": "nothing" if same else "done" if apply else "ready"}
            if (instance, apply) in self.answers:
                code, change = self.answers[(instance, apply)]
        result |= change
        if result["state"] == "done":
            self.hosts[instance], result["pushed"] = sha, True
        if apply and self.on_apply:
            self.on_apply()
        return code, "log line\n" + json.dumps(result) + "\n"

    @property
    def applied(self):
        return [(instance, sha) for instance, sha, kind in self.calls if kind == "apply"]


class MergeDeployTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.enterClassContext(mock.patch.dict(os.environ, QUIET_GIT))
        cls.template = Path(cls.enterClassContext(tempfile.TemporaryDirectory())).resolve()
        World.template(cls.template)
        cls.start = World(cls.template, "").git("rev-parse", "HEAD")

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        shutil.copytree(self.template, self.root, dirs_exist_ok=True)
        self.world = World(self.root, self.start)
        self.checkout, self.state = self.root / "checkout", self.root / "state"
        self.state.mkdir()
        self.known = json.dumps({"label_id": 7})
        (self.state / "state.json").write_text(self.known)
        self.sent, self.log = [], ""

    def job(self, apply=True, instances=("home",)):
        return md.MergeDeploy(self.world, md.Checkout(self.checkout), OWNER, list(instances), self.state, apply,
                              hactl=self.world.hactl, notify=lambda *message: self.sent.append(message))

    def run_pass(self, job=None, **kwargs):
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(out):
            code = md.one_pass(job or self.job(**kwargs))
        self.log = out.getvalue()
        return code

    def titles(self):
        return [title for title, _, _ in self.sent]

    def assert_held(self, *words, messages=1):
        self.assertEqual(self.run_pass(), 0, self.log)
        self.assertEqual(self.world.applied, [])
        for word in words:
            self.assertIn(word, self.log)
        self.run_pass()
        self.assertEqual(len(self.sent), messages, self.sent)

    def assert_stopped(self, *words):
        self.run_pass()
        self.assertTrue((self.state / "stop").exists(), self.log)
        for word in words:
            self.assertIn(word, self.sent[-1][1])
        calls, sent = list(self.world.calls), len(self.sent)
        self.run_pass()
        self.assertEqual((self.world.calls, len(self.sent)), (calls, sent))

    # What is deployed

    def test_an_approved_merge_is_deployed_once_to_each_instance(self):
        sha = self.world.approved()
        self.run_pass(instances=("home", "cabin"))
        self.run_pass(instances=("home", "cabin"))
        self.assertEqual(self.world.applied, [("home", sha), ("cabin", sha)])
        self.assertEqual(self.titles(), ["home deployed", "cabin deployed"])
        self.assertEqual((len(self.world.calls), self.world.probes), (4, 2))

    def test_without_apply_it_only_previews(self):
        self.world.approved()
        self.run_pass(apply=False)
        self.assertEqual([kind for _, _, kind in self.world.calls], ["preview"])
        self.assertIn("would deploy", self.log)
        self.assertEqual(([path.name for path in self.state.iterdir()], self.sent), (["state.json"], []))
        self.assertEqual((self.state / "state.json").read_text(), self.known)

    def test_a_squash_merge_waits_for_its_label(self):
        number = self.world.open()
        sha = self.world.merge(number, style="squash")
        self.run_pass()
        self.assertEqual((self.world.calls, self.sent), ([], []))
        self.world.label(number)
        self.run_pass()
        self.assertEqual(self.world.applied, [("home", sha)])

    def test_merges_in_a_row_go_out_together_when_each_is_approved(self):
        self.world.approved({"instances/home/a.yaml": "1\n"})
        sha = self.world.approved({"instances/home/b.yaml": "1\n"})
        self.run_pass()
        self.assertEqual(self.world.applied, [("home", sha)])

    def test_a_merge_that_changes_nothing_on_the_host_is_said_once(self):
        self.world.approved({"docs/x.md": "x\n"})
        self.run_pass()
        self.run_pass()
        self.assertEqual((len(self.world.calls), self.world.probes, len(self.sent)), (1, 1, 1))
        self.assertIn("changes no file", self.sent[0][0])
        self.assertIn("every later merge is refused", self.sent[0][1])

    def test_a_revert_is_a_change_like_any_other(self):
        self.world.approved()
        self.run_pass()
        sha = self.world.approved({CONFIG: "a: 1\n"})
        self.run_pass()
        self.assertEqual(self.world.applied[-1], ("home", sha))

    # Approval

    def test_a_label_counts_only_if_the_owner_set_it_last(self):
        for before, after, word in (
            ([], [], None), ([], [(OWNER, True), (AGENT, False)], None), ([], [(AGENT, True)], "added by robot"),
            ([(OWNER, True)], [], ""), ([(OWNER, True)], [(OWNER, False), (OWNER, True)], ""),
            ([(AGENT, True)], [(AGENT, False), (OWNER, True)], ""),
        ):
            with self.subTest(before=before, after=after):
                self.world.calls.clear()
                self.sent.clear()
                self.world.hosts["home"] = self.world.git("rev-parse", "main")
                number = self.world.open({f"instances/home/{len(self.world.pulls)}.yaml": "1\n"})
                for user, add in before:
                    self.world.label(number, user, add)
                self.world.merge(number)
                for user, add in after:
                    self.world.label(number, user, add)
                self.run_pass()
                self.run_pass()
                self.assertEqual(len(self.world.applied), int(word == ""), self.log)
                self.assertEqual(len(self.sent), int(word is not None))
                self.assertIn(word or "", self.sent[0][1] if self.sent else "")

    def test_a_label_set_again_as_the_message_asks_deploys(self):
        number = self.world.open()
        self.world.label(number)
        self.world.push(number)
        self.world.merge(number)
        self.run_pass()
        self.assertIn("remove the label and add it again", self.sent[0][1])
        self.world.label(number, add=False)
        self.world.label(number)
        self.run_pass()
        self.assertEqual(len(self.world.applied), 1)

    def test_toggling_the_label_is_one_message(self):
        number = self.world.open()
        self.world.merge(number)
        for _ in range(4):
            self.world.label(number, AGENT)
            self.run_pass()
            self.world.label(number, AGENT, add=False)
            self.run_pass()
        self.assertEqual((len(self.sent), self.world.calls), (1, []))

    def test_a_removal_that_the_pages_hide_still_counts(self):
        number = self.world.open()
        self.world.merge(number)
        self.world.label(number)
        self.world.label(number, add=False)
        self.world.label(number, AGENT)
        real = self.world.get
        self.world.get = lambda path, page=None, **query: (
            [] if path.startswith("issues/") and (page or 0) > 2 else real(path, page=page, **query))
        self.assert_held("added by robot")

    def test_a_merge_by_somebody_else_does_not_count(self):
        number = self.world.open()
        self.world.merge(number, AGENT)
        self.world.label(number)
        self.assert_held("merged by robot")

    def test_a_merge_without_a_commit_of_its_own_is_refused(self):
        for recorded in (False, True):
            with self.subTest(recorded=recorded):
                self.sent.clear()
                self.world.hosts["home"] = self.world.git("rev-parse", "main")
                number = self.world.open({f"instances/home/{recorded}.yaml": "1\n"})
                if recorded:
                    head = self.world.git("rev-parse", "HEAD")
                    self.world.event(number, "pull_push", AGENT, json.dumps({"is_force_push": False, "commit_ids": [head]}))
                self.world.merge(number, style="fast-forward")
                self.world.label(number)
                if recorded:
                    self.world.git("push", "-q", "--force", "origin", f"{self.start}:refs/pull/{number}/head")
                self.assert_held("carry unlabelled commits")

    def test_the_pull_request_head_is_the_one_first_seen(self):
        number = self.world.open()
        self.world.merge(number, style="fast-forward")
        self.world.label(number)
        self.run_pass()
        self.world.git("push", "-q", "--force", "origin", f"{self.start}:refs/pull/{number}/head")
        self.run_pass()
        self.assertEqual((self.world.calls, len(self.sent)), ([], 1))
        self.assertIn("carry unlabelled commits", self.sent[0][1])

    def test_a_label_that_is_not_the_one_it_was_stops_and_counts_only_from_then_on(self):
        number = self.world.open()
        self.run_pass()
        self.world.labels = [{"id": 7, "name": "old"}, {"id": 8, "name": md.LABEL}]
        sha = self.world.merge(number)
        self.world.label(number, label=self.world.labels[1])
        self.assert_stopped("another one than before")
        self.assertEqual(self.world.calls, [])
        (self.state / "stop").unlink()
        self.assert_held("before this script knew the label", messages=2)
        for add in (False, True):
            self.world.label(number, add=add, label=self.world.labels[1])
        self.run_pass()
        self.assertEqual(self.world.applied, [("home", sha)])

    def test_a_label_on_an_open_pull_request_from_before_the_first_run_does_not_count(self):
        (self.state / "state.json").unlink()
        number = self.world.open()
        self.world.label(number, label=self.world.labels[1])
        self.world.labels = [{"id": 8, "name": md.LABEL}]
        self.run_pass()
        sha = self.world.merge(number)
        self.assert_only_a_new_label_counts(number, sha, self.world.labels[0])

    # A label from before the merge

    def assert_refused_before_the_merge(self, *words, style="merge", user=OWNER, number=1):
        """Merge what was labelled, and want no deploy, one message, and a new label to be enough unless somebody else merged."""
        sha = self.world.merge(number, user, style=style)
        self.assert_held(*words)
        self.assertEqual(self.world.calls, [])
        self.assertEqual(self.status()[0]["state"], "by hand")
        self.world.label(number, add=False)
        self.world.label(number)
        self.run_pass()
        self.assertEqual(self.world.applied, [("home", sha)] if user == OWNER else [])

    def status(self):
        return json.loads((self.state / "status.json").read_text())["items"]

    def open_and_label(self):
        number = self.world.open()
        self.world.label(number)
        return number

    def test_the_owner_labels_and_merges_with_nothing_in_between(self):
        for style in ("merge", "squash"):
            with self.subTest(style=style):
                number = self.world.open({f"instances/home/{style}.yaml": "1\n"})
                self.world.push(number)
                self.world.push(number, force=True)
                self.world.label(number)
                sha = self.world.merge(number, style=style)
                self.run_pass()
                self.assertEqual(self.world.applied[-1], ("home", sha), self.log)
        self.assertEqual(self.titles(), ["home deployed"] * 2)

    def test_what_leaves_the_content_alone_does_not_matter(self):
        number = self.open_and_label()
        for kind in sorted(md.HARMLESS - {"label"}):
            self.world.event(number, kind, AGENT, "2")
        self.world.label(number, AGENT, label=self.world.labels[1])
        self.world.direct({"docs/x.md": "x\n"})
        sha = self.world.merge(number)
        self.world.event(number, "delete_branch", OWNER)
        self.run_pass()
        self.assertEqual(self.world.applied, [("home", sha)], self.log)

    def test_a_push_after_the_label_is_refused(self):
        for force in (False, True):
            with self.subTest(force=force):
                self.setUp()
                self.world.push(self.open_and_label(), force=force)
                self.assert_refused_before_the_merge("changed after its label (pull_push)")

    def test_a_push_that_is_recorded_only_after_the_merge_is_refused(self):
        number = self.open_and_label()
        self.world.push(number, silent=True)
        self.world.merge(number)
        self.world.event(number, "pull_push", AGENT, json.dumps({"is_force_push": False, "commit_ids": ["a" * 40]}))
        self.assert_held("changed after its label (pull_push)")

    def test_a_push_in_the_second_of_the_label_is_refused(self):
        number = self.world.open()
        self.world.push(number, check=False)
        self.world.frozen = True
        self.world.label(number)
        self.world.frozen = False
        self.assert_refused_before_the_merge("changed in the same second")

    def test_another_target_branch_after_the_label_is_refused(self):
        number = self.open_and_label()
        self.world.event(number, "change_target_branch", AGENT)
        self.world.event(number, "change_target_branch", AGENT)
        self.assert_refused_before_the_merge("changed after its label (change_target_branch)")

    def test_an_event_of_an_unknown_type_after_the_label_is_refused(self):
        self.world.event(self.open_and_label(), "swap_head", AGENT)
        self.assert_refused_before_the_merge("changed after its label (swap_head)")

    def test_a_label_removed_before_or_after_the_merge_does_not_count(self):
        for user, merge_first in ((OWNER, False), (AGENT, False), (AGENT, True)):
            with self.subTest(user=user, merge_first=merge_first):
                number = self.open_and_label()
                if merge_first:
                    self.world.merge(number)
                self.world.label(number, user, add=False)
                if not merge_first:
                    self.world.merge(number)
                self.run_pass()
                self.assertEqual((self.world.calls, self.sent), ([], []))

    def test_a_label_added_twice_counts_from_the_second_time(self):
        number = self.open_and_label()
        self.world.push(number)
        self.world.label(number)
        sha = self.world.merge(number)
        self.run_pass()
        self.run_pass()
        self.assertEqual(self.world.applied, [("home", sha)])

    def test_a_label_by_the_agent_after_the_owner_does_not_count(self):
        number = self.open_and_label()
        self.world.label(number, AGENT)
        self.assert_refused_before_the_merge("added by robot")

    def test_a_labelled_merge_by_anyone_else_does_not_count(self):
        self.open_and_label()
        self.assert_refused_before_the_merge("merged by robot", user=AGENT)

    def test_a_label_older_than_the_first_run_does_not_count(self):
        number = self.open_and_label()
        (self.state / "state.json").write_text(json.dumps({"label_id": 7, "labels_after": self.world.event_id}))
        self.assert_refused_before_the_merge("before this script knew the label", number=number)

    def test_a_fast_forward_of_what_was_labelled_is_refused(self):
        self.open_and_label()
        self.world.merge(1, style="fast-forward")
        self.assert_held("carry unlabelled commits")

    def test_a_rebase_is_deployed_only_when_every_commit_is_accounted_for(self):
        number = self.open_and_label()
        self.world.direct({"docs/x.md": "x\n"})
        sha = self.world.merge(number, style="rebase")
        self.run_pass()
        self.assertEqual(self.world.applied, [("home", sha)], self.log)
        number = self.world.open({"instances/home/a.yaml": "1\n"})
        self.world.push(number)
        self.world.label(number)
        self.world.direct({"docs/x.md": "y\n"})
        self.world.merge(number, style="rebase")
        self.run_pass()
        self.assertEqual(len(self.world.applied), 1)
        self.assertIn("direct push or has no label", self.log)

    def test_a_push_that_the_timeline_lacks_is_found_in_the_merge(self):
        for style, check in (("merge", True), ("squash", True), ("merge", False), ("squash", False)):
            with self.subTest(style=style, check=check):
                self.setUp()
                number = self.open_and_label()
                self.world.event(number, "close", AGENT)
                self.world.push(number, silent=True, check=check)
                self.world.event(number, "reopen", AGENT)
                self.assert_refused_before_the_merge("another last commit than it had when it was labelled", style=style)

    def test_a_pull_request_ref_moved_back_after_the_merge_hides_nothing(self):
        for style in ("merge", "squash"):
            with self.subTest(style=style):
                self.setUp()
                number = self.open_and_label()
                head = self.world.git("rev-parse", f"topic-{number}")
                self.world.push(number, silent=True)
                self.world.merge(number, style=style)
                self.world.git("push", "-q", "--force", "origin", f"{head}:refs/pull/{number}/head")
                self.assert_held("does not show that it is what was labelled")

    def test_a_merge_of_another_commit_with_the_same_files_is_refused(self):
        number = self.open_and_label()
        head = self.world.git("rev-parse", f"topic-{number}")
        self.world.git("commit", "-q", "--amend", "-m", "Other")
        self.world.merge(number)
        self.assertEqual(self.world.git("rev-parse", f"refs/pull/{number}/head", cwd=self.world.origin), head)
        self.assert_held("does not show that it is what was labelled")

    def test_a_branch_deleted_after_the_label_and_before_the_merge_is_refused(self):
        self.world.event(self.open_and_label(), "delete_branch", AGENT)
        self.assert_refused_before_the_merge("changed after its label (delete_branch)")

    def test_a_reopening_before_the_label_needs_a_check_after_it(self):
        number = self.world.open()
        self.world.event(number, "reopen", AGENT)
        self.world.label(number)
        self.assert_refused_before_the_merge("check shows which commit")
        number = self.world.open({"instances/home/a.yaml": "1\n"})
        self.world.event(number, "reopen", AGENT)
        self.world.check_pull(number)
        self.world.label(number)
        sha = self.world.merge(number)
        self.run_pass()
        self.assertEqual(self.world.applied[-1], ("home", sha))

    def test_only_a_check_of_this_pull_request_from_before_the_label_shows_its_commit(self):
        for changes in ({"event": "push"}, {"prettyref": "#2"}, {"workflow_id": "other.yml"}, {"created": "2099-01-01T00:00:00Z"}):
            with self.subTest(changes=changes):
                self.setUp()
                self.open_and_label()
                self.world.runs[0].update(changes)
                self.assert_refused_before_the_merge("check shows which commit")

    def test_a_time_that_cannot_be_read_is_refused(self):
        for change in ({"created_at": None}, {"created_at": "yesterday"}, {"created_at": "2026-01-01T00:00:00"}):
            with self.subTest(change=change):
                self.setUp()
                self.world.timelines[self.open_and_label()][0].update(change)
                self.assert_refused_before_the_merge("cannot be read")

    def test_a_push_whose_entry_cannot_be_read_is_refused(self):
        for body in ("no json", "[]", "null", "{}", '{"commit_ids": 1}'):
            with self.subTest(body=body):
                self.setUp()
                number = self.world.open()
                self.world.event(number, "pull_push", AGENT, body)
                self.world.label(number)
                self.world.merge(number)
                self.assert_held("cannot be read")
        self.setUp()
        number = self.world.open()
        self.world.event(number, "pull_push", AGENT, '{"is_force_push": false, "commit_ids": null}')
        self.world.label(number)
        self.assert_refused_before_the_merge("another last commit")

    def test_a_timeline_that_is_not_complete_is_refused_and_said(self):
        self.world.push(self.open_and_label())
        self.world.merge(1)
        real = self.world.get
        for name, change in (
            ("cut", lambda whole: whole[:1]), ("without the push", lambda whole: [e for e in whole if e["type"] != "pull_push"]),
            ("broken entry", lambda whole: [*whole, None]), ("entry without a type", lambda whole: [*whole, {"id": 99}]),
            ("twice", lambda whole: whole + whole[:1]), ("empty", lambda whole: None),
        ):
            with self.subTest(name=name):
                self.sent.clear()
                (self.state / "state.json").write_text(self.known)
                self.world.get = lambda path, page=None, change=change, **query: (
                    change(real(path)) if path.startswith("issues/") and page is None else real(path, page=page, **query))
                self.assert_held("was not read completely")
                self.assertIn("not read completely", self.sent[0][1])
        self.world.get = lambda path, page=None, **query: (
            (real(path, page=page) or [])[:1] if path.startswith("issues/") and page is None else [] if path.startswith("issues/") else
            real(path, page=page, **query))
        self.sent.clear()
        (self.state / "state.json").write_text(self.known)
        self.assert_held("names 0 merges")

    def test_the_order_of_the_timeline_does_not_matter(self):
        number = self.open_and_label()
        self.world.push(number)
        self.world.timelines[number].reverse()
        self.assert_refused_before_the_merge("changed after its label")
        number = self.world.open({"instances/home/a.yaml": "1\n"})
        self.world.push(number)
        self.world.label(number)
        sha = self.world.merge(number)
        self.world.timelines[number].reverse()
        self.run_pass()
        self.assertEqual(self.world.applied[-1], ("home", sha))

    # Direct pushes that change nothing

    def test_a_direct_push_of_only_docs_between_two_merges_holds_nothing(self):
        self.world.labelled({"instances/home/a.yaml": "1\n"})
        self.world.direct({"docs/notes/x.md": "x\n", "state/home.json": "{}\n", "docs/caf\udce9.md": "x\n"})
        sha = self.world.labelled({"instances/home/b.yaml": "1\n"})
        self.run_pass()
        self.assertEqual(self.world.applied, [("home", sha)], self.log)

    def test_any_other_direct_push_still_holds(self):
        for name, change in {
            "dependencies": {"files": {"docs/dependencies.md": "x\n"}}, "a mixed push": {"files": {"docs/x.md": "x\n", CONFIG: "b: 1\n"}},
            "a like name": {"files": {"docs.md": "x\n"}}, "a symlink": {"files": {}, "link": "docs/x.md"},
            "a submodule": {"files": {}, "submodule": "docs/x"},
            "a mode": {"files": {}, "mode": "docs/old.md"},
        }.items():
            with self.subTest(name=name):
                self.setUp()
                self.world.hosts["home"] = self.world.direct({"docs/old.md": "x\n"})
                self.world.labelled({"instances/home/a.yaml": "1\n"})
                self.world.direct(**change)
                self.assert_held("direct push or has no label", messages=0)

    def test_a_submodule_that_the_checkout_is_told_to_ignore_is_seen(self):
        with_file = self.world.direct({".gitmodules": '[submodule "x"]\n\tpath = docs/x\n\turl = ./x\n\tignore = all\n'})
        added = self.world.direct({"docs/y.md": "y\n"}, submodule="docs/x")
        checkout = md.Checkout(self.checkout)
        checkout.fetch_main()
        checkout.move(with_file)
        self.assertFalse(checkout.is_inert(added))

    def test_a_rename_into_docs_or_a_merge_of_docs_still_holds(self):
        self.world.labelled({"instances/home/a.yaml": "1\n"})
        (self.world.work / "docs").mkdir()
        self.world.git("mv", CONFIG, "docs/x.md")
        self.world.direct({})
        self.assert_held("direct push or has no label", messages=0)
        self.setUp()
        self.world.labelled({"instances/home/a.yaml": "1\n"})
        self.world.merge(self.world.open({"docs/x.md": "x\n"}))
        self.assert_held("direct push or has no label", messages=0)

    def test_an_inert_push_that_hactl_refuses_is_left_to_a_person_once(self):
        self.world.direct({"state/home.json": "{}\n"})
        sha = self.world.labelled()
        self.world.answers[("home", False)] = (3, {"state": "refused", "reasons": ["it changes state/home.json"]})
        for _ in range(3):
            self.run_pass()
        self.assertEqual((len(self.world.calls), len(self.sent)), (1, 1))
        self.assertIn("Deploy it by hand", self.sent[0][1])
        self.assertEqual([(item["merge"], item["state"]) for item in self.status()], [(sha, "by hand")])

    # Waiting within a run

    def poll(self, on_sleep=lambda count: None, **kwargs):
        """Run as the timer does, with a clock that only sleeping moves; return the exit code and the number of sleeps."""
        slept = []

        def sleep(seconds):
            slept.append(seconds)
            on_sleep(len(slept))

        clock = SimpleNamespace(sleep=sleep, monotonic=lambda: sum(slept), time=time.time)
        with mock.patch.object(md, "time", clock), \
                contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(out):
            code = md.poll(self.job(**kwargs))
        self.log = out.getvalue()
        self.assertLessEqual(sum(slept), md.POLL_FOR)
        return code, len(slept)

    def test_a_merge_that_waits_for_its_check_is_looked_at_again_soon(self):
        sha = self.world.labelled()
        self.world.runs[-1]["status"] = "running"

        def finish(count):
            self.assertEqual((self.status()[0]["state"], self.world.probes), ("waiting", 1))
            if count == 3:
                self.world.check(sha)

        self.assertEqual(self.poll(finish), (0, 3))
        self.assertEqual(self.world.applied, [("home", sha)])

    def test_nothing_else_is_worth_waiting_for(self):
        self.assertEqual(self.poll(), (0, 0))
        self.world.merge(self.world.open())
        self.assertEqual(self.poll(), (0, 0))
        self.world.labelled({"instances/home/a.yaml": "1\n"})
        self.assertEqual(self.poll(), (0, 0))
        self.world.hosts["home"] = self.world.git("rev-parse", "main")
        self.world.labelled({"instances/home/b.yaml": "1\n"})
        self.world.runs[-1]["status"] = "failure"
        self.assertEqual(self.poll(), (0, 0))
        self.world.runs[-1]["status"] = "running"
        self.assertEqual(self.poll(apply=False), (0, 0))
        self.world.on_call = lambda _path: 1 / 0
        self.assertEqual(self.poll(), (1, 0))

    def test_another_deploy_on_the_host_is_waited_for(self):
        sha = self.world.labelled()
        self.world.answers[("home", True)] = (75, {"state": "refused", "reasons": ["locked"]})
        self.assertEqual(self.poll(lambda count: self.world.answers.clear()), (0, 1))
        self.assertEqual(self.world.hosts["home"], sha)

    def test_waiting_ends_and_counts_by_time_towards_the_message(self):
        self.world.labelled()
        self.world.runs.pop()
        self.assertEqual(self.poll(), (0, md.POLL_FOR // md.POLL))
        held = [merge["held"] for merge in json.loads((self.state / "state.json").read_text())["merges"].values()]
        self.assertEqual(held, [md.POLL_FOR // md.INTERVAL + 1])
        for _ in range(3):
            self.poll()
        self.assertEqual(len(self.sent), 1)

    # The status

    def test_the_status_names_each_merge_and_instance(self):
        sha = self.world.labelled()
        states = []
        self.world.on_hactl = lambda _sha, _apply: states.append(self.status()[0]["state"] if (self.state / "status.json").exists() else None)
        self.world.answers[("cabin", False)] = (3, {"state": "refused", "reasons": ["it deletes\x1b[31m\u202e 1\nfile " + "x" * 999]})
        self.run_pass(instances=("home", "cabin"))
        self.assertEqual(states[:3], [None, "waiting", "running"])
        status = json.loads((self.state / "status.json").read_text())
        self.assertEqual((status["v"], type(status["at"]), len(status["items"])), (1, int, 1))
        item = status["items"][0]
        self.assertTrue(item["note"].startswith("cabin: Deploy it by hand. It deletes[31m 1 file xxx"), item["note"])
        self.assertEqual((len(item["note"]), type(item.pop("at"))), (md.SHOWN_TEXT, int))
        self.assertEqual({**item, "note": ""}, {
            "pull": 1, "url": "https://git.example.com/o/r/pulls/1", "merge": sha, "state": "by hand",
            "instances": {"home": "done", "cabin": "by hand"}, "note": ""})
        self.assertEqual([path.name for path in self.state.glob("*.tmp")], [])

    def test_the_status_follows_a_label_a_stop_and_a_deploy_by_hand(self):
        sha = self.world.labelled()
        self.world.runs[-1]["status"] = "running"
        self.run_pass()
        self.assertEqual(self.status()[0]["state"], "waiting")
        (self.state / "stop").touch()
        self.run_pass()
        self.assertEqual((self.status()[0]["state"], self.status()[0]["note"]), ("by hand", "Automatic deploys are stopped."))
        (self.state / "stop").unlink()
        self.run_pass()
        self.assertEqual(self.status()[0]["state"], "waiting")
        self.world.label(1, add=False)
        self.run_pass()
        self.assertEqual(self.status()[0]["state"], "none")
        self.world.hosts["home"] = self.world.labelled({"instances/home/a.yaml": "1\n"})
        self.world.label(1)
        self.run_pass()
        self.assertEqual({item["merge"]: item["state"] for item in self.status()}, {sha: "done", self.world.hosts["home"]: "done"})
        self.assertEqual(self.world.applied, [])

    def test_the_status_holds_the_newest_twenty_and_stays_the_same_when_nothing_happens(self):
        for number in range(3):
            self.world.labelled({f"instances/home/{number}.yaml": "1\n"})
        self.enterContext(mock.patch.object(md, "SHOWN_ITEMS", 2))
        self.run_pass()
        items = self.status()
        self.assertEqual([item["pull"] for item in items], [3, 2])
        with mock.patch.object(md.time, "time", return_value=time.time() + 100):
            self.run_pass()
        self.assertEqual(self.status(), items)

    def test_a_crash_between_a_deploy_and_the_state_is_a_failure_that_is_not_repeated(self):
        sha = self.world.labelled()

        def crash():
            raise KeyboardInterrupt

        self.world.on_apply = crash
        with self.assertRaises(KeyboardInterrupt):
            self.run_pass()
        self.world.on_apply = None
        self.assertEqual((self.world.hosts["home"], self.status()[0]["state"]), (sha, "running"))
        self.assert_stopped("interrupted", "not known whether")
        self.assertEqual(self.status()[0]["state"], "failed")
        (self.state / "stop").unlink()
        self.run_pass()
        self.assertEqual(self.world.applied, [("home", sha)])

    def test_a_status_that_cannot_be_written_stops_no_deploy(self):
        self.world.labelled()
        (self.state / "status.json").mkdir()
        self.assertEqual(self.run_pass(), 0)
        self.assertEqual(self.titles(), ["home deployed"])
        self.assertIn("status could not be written", self.log)

    def assert_only_a_new_label_counts(self, number, sha, label):
        self.run_pass()
        self.assertEqual(self.world.calls, [])
        self.assertIn("before this script knew the label", self.sent[-1][1])
        for add in (False, True):
            self.world.label(number, add=add, label=label)
        self.run_pass()
        self.assertEqual(self.world.applied, [("home", sha)])

    def merged_with_another_label(self):
        """Return a merge that the owner gave a label which somebody then renames."""
        number = self.world.open()
        sha = self.world.merge(number)
        self.world.label(number, label=self.world.labels[1])
        return number, sha, {"id": 8, "name": md.LABEL}

    def test_after_no_label_of_the_name_older_ones_do_not_count(self):
        number, sha, renamed = self.merged_with_another_label()
        self.world.labels = []
        self.assert_stopped("has 0 labels")
        (self.state / "stop").unlink()
        self.run_pass()
        self.world.labels = [renamed]
        self.assert_only_a_new_label_counts(number, sha, renamed)

    def test_after_two_labels_of_the_name_older_ones_do_not_count(self):
        number, sha, renamed = self.merged_with_another_label()
        self.world.labels = [self.world.labels[0], renamed]
        self.assert_stopped("has 2 labels")
        (self.state / "stop").unlink()
        self.world.labels = [renamed]
        self.assert_only_a_new_label_counts(number, sha, renamed)

    def test_labels_from_before_the_first_run_do_not_count_except_in_a_trial(self):
        (self.state / "state.json").unlink()
        sha = self.world.approved()
        self.run_pass(apply=False)
        self.assertEqual([kind for _, _, kind in self.world.calls], ["preview"])
        self.world.calls.clear()
        self.assert_only_a_new_label_counts(1, sha, self.world.labels[0])
        self.assertFalse((self.state / "stop").exists())

    def test_labels_from_before_a_damaged_state_do_not_count(self):
        sha = self.world.approved()
        (self.state / "state.json").write_text("{")
        self.assert_stopped("do not count any more")
        (self.state / "stop").unlink()
        self.assert_only_a_new_label_counts(1, sha, self.world.labels[0])

    def test_direct_pushes_alone_are_silent_and_leave_the_host_alone(self):
        for value in "567":
            self.world.direct({CONFIG: f"a: {value}\n"})
            for _ in range(md.PATIENCE):
                self.run_pass()
        self.assertEqual((self.sent, self.world.calls, self.world.probes), ([], [], 0))

    def test_a_host_without_a_record_is_one_message_however_many_pushes_follow(self):
        self.world.hosts["home"] = None
        self.world.approved()
        with mock.patch.object(md, "PATIENCE", 3):
            for value in range(3):
                for _ in range(3):
                    self.run_pass()
                self.world.direct({CONFIG: f"b: {value}\n"})
        self.assertEqual(self.titles(), ["home: any merge not deployed yet"])

    def test_push_records_that_cannot_be_read_hold_that_merge_alone(self):
        for body in ("no json", "[]", "null", "{}"):
            with self.subTest(body=body):
                self.world.calls.clear()
                self.sent.clear()
                self.world.hosts["home"] = self.world.git("rev-parse", "main")
                number = self.world.open({f"instances/home/{len(self.world.pulls)}.yaml": "1\n"})
                self.world.event(number, "pull_push", AGENT, body)
                self.world.merge(number)
                self.world.label(number)
                self.assert_held("cannot be read")

    def test_a_merge_labelled_again_after_a_failure_is_counted_anew(self):
        sha = self.world.approved()
        self.world.runs.clear()
        self.enterContext(mock.patch.object(md, "PATIENCE", 3))
        for _ in range(4):
            self.run_pass()
        self.world.check(sha)
        self.world.answers[("home", True)] = (1, {"state": "failed", "reasons": ["bad"], "pushed": True})
        self.run_pass()
        (self.state / "stop").unlink()
        self.world.label(1, add=False)
        self.world.label(1)
        self.world.answers[("home", True)] = (75, {"state": "refused", "reasons": ["locked"]})
        self.sent.clear()
        for count in (0, 0, 1, 1):
            self.run_pass()
            self.assertEqual(len(self.sent), count)
        self.assertIn("Locked", self.sent[0][1])

    def test_a_direct_push_holds_a_labelled_merge_quietly_until_it_is_deployed(self):
        for direct_first in (True, False):
            with self.subTest(direct_first=direct_first):
                self.world.calls.clear()
                self.sent.clear()
                name = f"instances/home/{direct_first}"
                direct = self.world.direct({f"{name}1.yaml": "1\n"}) if direct_first else None
                sha = self.world.approved({f"{name}2.yaml": "1\n"})
                direct = direct or self.world.direct({f"{name}1.yaml": "1\n"})
                self.run_pass()
                self.assertEqual((self.world.calls, self.sent), ([], []))
                self.assertIn(f"{direct[:12]} is not deployed", self.log)
                self.world.hosts["home"] = direct
                self.run_pass()
                self.assertEqual(self.world.applied, [("home", sha)] if direct_first else [])

    def test_a_merge_held_for_long_is_one_message_for_each_instance(self):
        self.world.merge(self.world.open({"instances/home/a.yaml": "1\n"}))
        self.world.approved({"instances/home/b.yaml": "1\n"})
        with mock.patch.object(md, "PATIENCE", 3):
            for value in range(6):
                self.world.direct({CONFIG: f"b: {value}\n"})
                self.run_pass(instances=("home", "cabin"))
                self.assertEqual(len(self.sent), 0 if value < 2 else 2)
        self.assertEqual(self.world.calls, [])
        self.assertIn("has no label", self.sent[0][1])

    def test_time_while_stopped_does_not_count(self):
        sha = self.world.approved()
        self.world.runs.clear()
        self.run_pass()
        (self.state / "stop").touch()
        for _ in range(md.PATIENCE + 1):
            self.run_pass()
        (self.state / "stop").unlink()
        self.run_pass()
        self.assertEqual(self.titles(), ["Automatic deploys are stopped"])
        self.world.check(sha)
        self.run_pass()
        self.assertEqual(self.world.applied, [("home", sha)])

    def test_an_unprotected_main_stops(self):
        self.world.protected = False
        self.assert_stopped("not protected")

    # The check

    def test_only_the_newest_push_run_of_the_workflow_on_main_counts(self):
        sha = self.world.approved()
        for changes in ({"commit_sha": self.start}, {"event": "pull_request"}, {"workflow_id": "other.yml"}, {"prettyref": "topic"}):
            with self.subTest(changes=changes):
                self.world.runs.clear()
                self.world.check(sha, **changes)
                self.run_pass()
                self.assertEqual((self.world.calls, self.sent), ([], []))
                self.assertIn("has not finished", self.log)
        self.world.check(sha)
        self.world.check(sha, "running")
        self.run_pass()
        self.assertEqual(self.world.calls, [])
        self.world.check(sha, "failure")
        self.assert_held("ended as failure")
        self.world.check(sha)
        self.run_pass()
        self.assertEqual(self.world.applied, [("home", sha)])

    # The checkout

    def test_the_checkout_goes_to_what_the_host_records_and_never_to_the_change(self):
        by_hand = self.world.direct({"tools/hactl/cli.py": "2\n", CONFIG: "a: 2\n"})
        self.world.hosts["home"] = by_hand
        sha = self.world.approved({"instances/home/a.yaml": "1\n"})
        self.run_pass()
        self.assertEqual(self.world.applied, [("home", sha)])
        self.assertEqual(self.world.git("rev-parse", "HEAD", cwd=self.checkout), by_hand)

    def test_every_refused_merge_and_reason_is_one_message(self):
        self.world.approved({"tools/hactl/cli.py": "2\n", CONFIG: "a: 2\n"})
        self.run_pass()
        self.world.approved({"instances/home/b.yaml": "1\n"})
        self.world.answers[("home", False)] = (3, {"state": "refused", "reasons": ["it deletes 40 files"]})
        for _ in range(3):
            self.run_pass()
        self.assertEqual((self.world.applied, len(self.world.calls), len(self.sent)), ([], 2, 2))
        for (_, body, _), reason in zip(self.sent, ("changes tools", "deletes 40 files")):
            self.assertIn("every later merge carries this one along", body)
            self.assertIn(reason, body)

    def test_setup_runs_only_for_other_locks_and_again_until_it_worked(self):
        log = self.root / "setup.log"
        self.world.hosts["home"] = self.world.direct({
            "uv.lock": "2\n", "Makefile": f"setup:\n\t@echo $${{MERGE_DEPLOY_TOKEN-none}} >> {log}; test -e {self.root}/ok\n"})
        sha = self.world.approved()
        with mock.patch.dict(os.environ, {"MERGE_DEPLOY_TOKEN": "secret"}):
            self.assertEqual(self.run_pass(), 1)
            self.assertEqual(self.world.calls, [])
            (self.root / "ok").touch()
            self.run_pass()
        self.assertEqual(self.world.applied, [("home", sha)])
        self.world.approved({CONFIG: "a: 9\n"})
        self.run_pass()
        self.assertEqual((len(self.world.applied), log.read_text()), (2, "none\nnone\n"))

    def test_local_changes_in_the_checkout_stop_and_ignored_files_do_not(self):
        (self.checkout / "secrets.yaml").write_text("x\n")
        self.world.approved()
        self.run_pass()
        self.assertEqual(len(self.world.applied), 1)
        (self.checkout / "json.py").write_text("")
        self.world.approved({CONFIG: "a: 9\n"})
        self.assert_stopped("local change")
        self.assertEqual(len(self.world.applied), 1)

    def test_a_checkout_off_main_stops_before_its_tools_run(self):
        self.world.approved()
        self.world.git("commit", "-q", "--allow-empty", "-m", "Own", cwd=self.checkout)
        self.assert_stopped("not part of main")
        self.assertEqual((self.world.calls, self.world.probes), ([], 0))

    # hactl's answers

    def test_a_refusal_leaves_the_other_instance_alone(self):
        sha = self.world.approved()
        self.world.answers[("home", False)] = (3, {"state": "refused", "reasons": ["it deletes 1 file(s)"]})
        self.run_pass(instances=("home", "cabin"))
        self.run_pass(instances=("home", "cabin"))
        self.assertEqual((self.world.applied, len(self.sent)), ([("cabin", sha)], 2))
        self.assertFalse((self.state / "stop").exists())

    def test_a_busy_lock_is_tried_again(self):
        for apply, change in ((False, {"previous": None}), (True, {"previous": None}), (True, {})):
            with self.subTest(apply=apply, change=change):
                sha = self.world.approved({f"instances/home/{len(self.world.pulls)}.yaml": "1\n"})
                self.world.answers[("home", apply)] = (75, {"state": "refused", "reasons": ["locked"], **change})
                self.run_pass()
                self.assertNotEqual(self.world.hosts["home"], sha)
                self.world.answers.clear()
                self.run_pass()
                self.assertEqual(self.world.hosts["home"], sha)
        self.assertEqual(set(self.titles()), {"home deployed"})

    def test_a_host_that_moves_is_tried_again_and_reported_once(self):
        other = self.world.git("commit-tree", "-m", "Other", f"{self.start}^{{tree}}")
        self.enterContext(mock.patch.object(md, "PATIENCE", 3))
        for at_apply in (False, True):
            with self.subTest(at_apply=at_apply):
                self.sent.clear()
                sha = self.world.approved({f"instances/home/{at_apply}.yaml": "1\n"})
                before = self.world.hosts["home"]

                def move(ref, apply, at_apply=at_apply, sha=sha):
                    if ref == sha and apply == at_apply:
                        self.world.hosts["home"] = other

                self.world.on_hactl = move
                for count in (0, 0, 1, 1):
                    self.world.hosts["home"] = before
                    self.run_pass()
                    self.assertEqual(len(self.sent), count)
                self.world.on_hactl = None
                self.world.hosts["home"] = before
                self.run_pass()
                self.assertEqual(self.world.hosts["home"], sha)
        self.assertFalse((self.state / "stop").exists())

    def test_a_host_on_a_commit_outside_main_runs_nothing(self):
        self.world.approved()
        for other in (self.world.git("commit-tree", "-m", "Other", f"{self.start}^{{tree}}"), "a" * 40):
            self.world.hosts["home"] = other
            self.assert_held("not part of main", messages=0)
            self.assertEqual(self.world.calls, [])

    def test_a_host_that_gives_no_answer_is_reported_for_that_instance_alone(self):
        sha = self.world.approved()
        real = self.world.hactl
        self.world.hactl = lambda checkout, instance, *args: (1, "x") if instance == "cabin" else real(checkout, instance, *args)
        with mock.patch.object(md, "PATIENCE", 3):
            for _ in range(5):
                self.run_pass(instances=("home", "cabin"))
        self.assertEqual(self.world.applied, [("home", sha)])
        self.assertEqual(self.titles(), ["home deployed", "cabin: any merge not deployed yet"])

    def test_a_failed_deploy_stops_everything_and_is_never_repeated(self):
        sha = self.world.approved()
        self.world.answers[("home", True)] = (1, {"state": "failed", "reasons": ["reload failed"], "pushed": True})
        self.assert_stopped("already be on the host", "Reload failed")
        self.assertTrue(self.sent[-1][1].startswith(f"To go back: ./hactl deploy -i home --ref {self.start} --rollback --apply\n"))
        (self.state / "stop").unlink()
        self.world.answers.clear()
        self.run_pass()
        pulls, self.world.pulls = self.world.pulls, {}
        self.run_pass()
        self.world.pulls = pulls
        self.run_pass()
        self.assertEqual(self.world.applied, [("home", sha)])
        self.world.label(1, add=False)
        self.world.label(1)
        self.run_pass()
        self.assertEqual(self.world.applied, [("home", sha)] * 2)

    def test_output_without_a_usable_result_is_a_failure(self):
        since = "c" * 40
        good = {"instance": "home", "ref": "a" * 40, "since": since, "previous": since, "state": "done", "reasons": [], "pushed": True}
        for code, output in (
            (0, ""), (0, "no json"), (0, "[]"), (-9, json.dumps(good)), (1, json.dumps(good)), (0, json.dumps(good) + "\ntrailing"),
            (0, json.dumps({**good, "ref": "b" * 40})), (0, json.dumps({**good, "instance": "x"})), (0, json.dumps({**good, "previous": None})),
            (0, json.dumps({**good, "previous": "d" * 40})), (0, json.dumps({**good, "since": "d" * 40})),
            (3, json.dumps({**good, "state": "refused", "previous": "main"})),
            (0, json.dumps({**good, "state": "fine"})), (0, json.dumps({**good, "state": []})),
        ):
            with self.subTest(code=code, output=output):
                self.assertEqual(md.read_result(code, output, "home", "a" * 40, since)["state"], "failed")
        self.assertEqual(md.read_result(0, "x\n" + json.dumps(good) + "\n", "home", "a" * 40, since), {**good, "retry": False, "busy": False})

    # Stops, crashes and messages

    def test_a_stop_file_holds_everything_until_it_is_removed(self):
        self.world.approved()
        (self.state / "stop").write_text("")
        self.run_pass()
        self.run_pass()
        self.assertEqual((self.world.calls, len(self.sent)), ([], 1))
        (self.state / "stop").unlink()
        self.run_pass()
        self.assertEqual(len(self.world.applied), 1)

    def test_an_interrupted_deploy_stops_and_is_not_repeated(self):
        self.world.approved()

        def crash():
            raise KeyboardInterrupt

        self.world.on_apply = crash
        with self.assertRaises(KeyboardInterrupt):
            self.run_pass()
        self.world.on_apply = None
        self.world.hosts["home"] = self.start
        self.assert_stopped("interrupted", "not known whether", f"--ref {self.start} --rollback")
        (self.state / "stop").unlink()
        self.run_pass()
        self.assertEqual(len(self.world.applied), 1)

    def test_main_or_the_label_changing_during_the_preview_is_noticed(self):
        self.world.approved({"instances/home/a.yaml": "1\n"})
        for change in (lambda: self.world.approved({"instances/home/b.yaml": "1\n"}), lambda: self.world.label(1, add=False)):
            self.world.calls.clear()
            changes = [change]
            self.world.on_hactl = lambda sha, _apply, changes=changes: sha != self.start and changes and changes.pop()()
            self.run_pass()
            self.assertEqual(([kind for _, _, kind in self.world.calls], changes), (["preview"], []))

    def test_api_errors_deploy_nothing_and_are_reported_after_a_while(self):
        self.world.approved()

        def fail(_path):
            raise RuntimeError("Forgejo answered 502")

        self.world.on_call = fail
        for _ in range(md.ALERT_AFTER_FAILURES + 1):
            self.assertEqual(self.run_pass(), 1)
        self.assertEqual((self.world.calls, len(self.sent)), ([], 1))
        self.world.on_call = None
        self.assertEqual(self.run_pass(), 0)
        self.assertEqual(len(self.world.applied), 1)

    def test_a_rejected_message_blocks_no_other_and_fails_the_run(self):
        self.world.approved()
        (self.state / "state.json").write_text(json.dumps({"label_id": 7, "outbox": [["bad", "x", "4"]]}))

        def send(*message):
            if message[0] == "bad":
                raise OSError("HTTP 400")
            self.sent.append(message)

        job = self.job()
        job.send = send
        self.assertEqual(self.run_pass(job), 1)
        self.assertEqual(self.titles(), ["home deployed"])
        self.assertEqual(self.run_pass(), 0)
        self.assertEqual(self.titles(), ["home deployed", "bad"])

    def test_a_reason_that_is_no_valid_text_or_very_long_still_arrives(self):
        self.world.approved()
        self.world.answers[("home", True)] = (1, {"state": "failed", "pushed": True, "reasons": ["bad \udcff name", *["é" * 400] * 60]})
        self.assert_stopped("Bad ? name", "Remove")
        with mock.patch.object(md, "call") as call, mock.patch.dict(os.environ, {"NTFY_URL": "http://127.0.0.1:1"}):
            md.send_ntfy("t", "x\udcff" + "é" * 5000, "4")
        data = call.call_args.args[0].data
        self.assertTrue(len(data) < 4096 and data.decode().startswith("x?é"))

    # The command

    def main(self, *args, **extra):
        """Run the command with a Forgejo that nobody answers for; return its code, output and direct messages."""
        env = {"MERGE_DEPLOY_FORGEJO_URL": "http://127.0.0.1:1", "MERGE_DEPLOY_REPO": "o/r", "MERGE_DEPLOY_TOKEN": "t",
               "MERGE_DEPLOY_OWNER": OWNER, "MERGE_DEPLOY_INSTANCES": "home", "MERGE_DEPLOY_CHECKOUT": str(self.checkout),
               "MERGE_DEPLOY_STATE_DIR": str(self.state), "NTFY_URL": "http://127.0.0.1:1", "XDG_RUNTIME_DIR": str(self.root),
               "MERGE_DEPLOY_HEARTBEAT_URL": "http://127.0.0.1:1", **extra}
        with mock.patch.dict(os.environ, env), mock.patch.object(sys, "argv", ["x", *args]), \
                mock.patch.object(md, "send_ntfy") as send, \
                contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(out):
            try:
                code = md.main()
            except SystemExit as error:
                code = error.code
        return code, out.getvalue(), [call.args for call in send.call_args_list]

    def test_two_passes_do_not_overlap(self):
        with open(self.state / "lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            code, output, _ = self.main("--apply")
        self.assertEqual(code, 0)
        self.assertIn("another run is active", output)
        self.assertNotIn("heartbeat", output)

    def test_apply_needs_a_heartbeat_and_calls_it_after_a_good_run(self):
        code, output, _ = self.main("--apply", MERGE_DEPLOY_HEARTBEAT_URL="")
        self.assertEqual(code, 2)
        self.assertIn("MERGE_DEPLOY_HEARTBEAT_URL", output)
        for result, calls in ((0, 1), (1, 0)):
            with mock.patch.object(md, "one_pass", return_value=result), mock.patch.object(md, "call") as call:
                self.assertEqual(self.main("--apply")[0], result)
            self.assertEqual(call.call_count, calls)

    def test_a_full_disk_sends_a_message_now_and_then(self):
        with mock.patch.object(md.Path, "write_text", side_effect=OSError(28, "No space left on device")):
            code, _, sent = self.main("--apply")
            self.assertEqual((code, len(sent)), (1, 1))
            self.assertIn("No space left", sent[0][1])
            self.assertEqual(self.main("--apply")[2], [])
            old = time.time() - md.ALERT_AGAIN
            os.utime(self.root / "merge-deploy-alert", (old, old))
            self.assertEqual(len(self.main("--apply")[2]), 1)

    def test_a_damaged_state_file_stops_with_a_message(self):
        self.world.approved()
        for content in ('{"merges": {', "[]", ""):
            with self.subTest(content=content):
                (self.state / "state.json").write_text(content)
                self.assert_stopped("state file was damaged")
                self.assertEqual((self.state / "state.damaged").read_text(), content)
                self.assertEqual(self.world.calls, [])
                (self.state / "stop").unlink()


class HactlTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

    def script(self, text):
        (self.root / "hactl").write_text(f"#!/bin/sh\n{text}\n")
        (self.root / "hactl").chmod(0o755)

    def test_it_gets_no_token_and_its_exit_code_comes_back(self):
        self.script('echo "$* ${MERGE_DEPLOY_TOKEN-none} ${NTFY_TOKEN-none}"; exit 75')
        with mock.patch.dict(os.environ, {"MERGE_DEPLOY_TOKEN": "a", "NTFY_TOKEN": "b"}):
            code, output = md.run_hactl(self.root, "home", "abc", "def", True)
        self.assertEqual((code, output), (75, "deploy -i home --ref abc --since def --unattended --apply none none\n"))

    def test_one_that_hangs_may_end_by_itself_and_report(self):
        self.script("trap 'echo last line; exit 1' TERM\necho first line\nsleep 5 &\nwait")
        with mock.patch.object(md, "HACTL_TIMEOUT", 0.5), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(md.run_hactl(self.root, "home", "abc", "def", False), (1, "first line\nlast line\n"))

    def test_one_that_does_not_end_is_killed_with_its_children(self):
        self.script("trap '' TERM\necho first line\n(sleep 2; echo x > survived) &\nwait; sleep 2")
        with mock.patch.object(md, "HACTL_TIMEOUT", 0.5), mock.patch.object(md, "TERM_GRACE", 0.5), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(md.run_hactl(self.root, "home", "abc", "def", False), (-9, "first line\n"))
        time.sleep(2)
        self.assertFalse((self.root / "survived").exists())

    def test_a_signal_to_the_script_ends_it_too(self):
        self.script("trap 'echo last line; exit 1' TERM\ntouch started\n(sleep 2; echo x > survived) &\nwait")
        code = ("import sys, pathlib; sys.path.insert(0, sys.argv[1]); import merge_deploy as md; md.raise_on_signals(); "
                "md.run_hactl(pathlib.Path(sys.argv[2]), 'home', 'a', 'b', True)")
        script = subprocess.Popen([sys.executable, "-c", code, str(Path(md.__file__).parent), str(self.root)], stdout=subprocess.PIPE, text=True)
        while not (self.root / "started").exists():
            time.sleep(0.05)
        script.terminate()
        self.assertEqual((script.communicate(timeout=30)[0], script.returncode), ("last line\n\n", 143))
        time.sleep(2)
        self.assertFalse((self.root / "survived").exists())


class ForgejoTest(unittest.TestCase):
    def setUp(self):
        outer = self
        self.seen = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                outer.seen.append((self.path, self.headers["Authorization"]))
                url = urlsplit(self.path)
                name, page = url.path.rsplit("/", 1)[1], int(parse_qs(url.query).get("page", ["1"])[0])
                code = {"gone": 404, "moved": 302, "broken": 500}.get(name, 200)
                body = {"list": [[1, 2], [3], []][min(page, 3) - 1], "keyed": {"statuses": [[4], None][min(page, 2) - 1]}}.get(name)
                self.send_response(code)
                if code == 302:
                    self.send_header("Location", "/elsewhere")
                self.end_headers()
                self.wfile.write(json.dumps(body).encode())

            do_POST = do_GET

            def log_message(self, *_args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.address = f"http://127.0.0.1:{server.server_port}/"
        self.forgejo = md.Forgejo(self.address, "o/r", "secret")

    def test_pages_are_read_until_an_empty_one(self):
        self.assertEqual(self.forgejo.pages("list", state="closed"), [1, 2, 3])
        self.assertEqual(self.forgejo.pages("keyed", key="statuses"), [4])
        self.assertEqual(self.seen[0], ("/api/v1/repos/o/r/list?state=closed&limit=50&page=1", "token secret"))

    def test_an_error_or_a_redirect_is_no_answer(self):
        for path in ("gone", "broken", "moved"):
            with self.assertRaises(RuntimeError) as raised:
                self.forgejo.get(path)
            self.assertNotIn("secret", str(raised.exception))
        self.assertNotIn("/elsewhere", [path for path, _ in self.seen])

    def test_ntfy_and_the_heartbeat_follow_no_redirect(self):
        with mock.patch.dict(os.environ, {"NTFY_URL": f"{self.address}moved", "NTFY_TOKEN": "secret"}):
            for send in (lambda: md.send_ntfy("t", "b", "4"), lambda: md.call(f"{self.address}moved")):
                with self.assertRaises(OSError):
                    send()
        self.assertEqual([path for path, _ in self.seen], ["/moved", "/moved"])


def run_one(name):
    log = io.StringIO()
    result = unittest.TextTestRunner(log).run(unittest.defaultTestLoader.loadTestsFromName(name, sys.modules[__name__]))
    return name, result.wasSuccessful(), log.getvalue()


if __name__ == "__main__":
    # Git makes these tests slow one by one, so each gets a process of its own.
    names = [f"{case.__name__}.{name}" for case in (MergeDeployTest, HactlTest, ForgejoTest)
             for name in unittest.defaultTestLoader.getTestCaseNames(case)]
    with ProcessPoolExecutor(max_workers=min(8, os.cpu_count() or 1)) as pool:
        results = list(pool.map(run_one, names))
    for name, passed, output in results:
        print("ok    " if passed else "FAILED", name, "" if passed else f"\n{output}")
    print(f"{len(results)} tests, {sum(not passed for _, passed, _ in results)} failed")
    sys.exit(not all(passed for _, passed, _ in results))
