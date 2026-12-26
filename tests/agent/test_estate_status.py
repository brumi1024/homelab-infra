"""Hermetic tests of what the ops box tells the board: fake answers of GitHub, Forgejo, hactl and Komodo, and real files of jobs."""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts/agent"))
import estate_status as es  # noqa: E402
import reconcile as rc  # noqa: E402
import usage  # noqa: E402
from build_change import PRIVATE, SECRETS, Config  # noqa: E402
from progress import Cleaner  # noqa: E402

CLEAN = Cleaner([*SECRETS.values(), *PRIVATE.values()])
NOW = 1_790_000_000.0
HEAD, MERGE, OLD = "a" * 40, "b" * 40, "c" * 40
FORGE = "https://git.example"
STACKS = "https://github.com/me/komodo-app-stacks/pull/7"
HOUSE = f"{FORGE}/me/ha-config/pulls/9"
JOB = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(NOW - 7200)) + "-00000a"
LATER = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(NOW - 3600)) + "-00000b"


def view(state="OPEN", author="me", checks=()):
    return {"state": state, "author": {"login": author}, "headRefOid": HEAD, "mergedAt": None, "mergeCommit": {"oid": MERGE} if state == "MERGED" else None,
            "statusCheckRollup": list(checks)}


class World:
    """Answers for every command and address; one that is an exception is raised."""

    def __init__(self):
        self.asked: list[str] = []
        self.view: object = view()
        self.log = "ci\tTest\t2026-01-02T03:04:05.0Z fine\nci\tTest\t2026-01-02T03:04:06.0Z ##[error]\x1b[31mboom\x1b[0m\n"
        self.running = {MERGE}
        self.origin = {"komodo-app-stacks": "https://github.com/me/komodo-app-stacks.git", "ha-config": "ssh://git@git.example:222/me/ha-config.git",
                       "homelab-infra": "https://github.com/me/homelab-infra.git"}
        self.hosts = {"home": OLD[:12], "sea": OLD[:12]}
        self.stacks = [{"name": "caddy-home", "info": {"state": "running", "deployed_hash": OLD[:7]}}, {"name": "monitoring-agent", "info": {"state": "down"}}]
        self.changed = "services/caddy/compose.yaml\n"
        self.pull = {"state": "open", "merged": False, "user": {"login": "agents"}, "head": {"sha": HEAD}}
        self.checks: dict = {"total_count": 1, "state": "success", "statuses": []}

    def run(self, *words, folder=None, seconds=0):
        self.asked.append(" ".join(words))
        match words:
            case ("gh", "api", "user", *_):
                return "me\n"
            case ("gh", "pr", "view", *_):
                if isinstance(self.view, Exception):
                    raise self.view
                return json.dumps(self.view)
            case ("gh", "run", "view", *_):
                return self.log
            case ("git", "-C", place, "remote", *_):
                return self.origin[Path(place).name]
            case ("git", "-C", _, "merge-base", _, merge, commit):
                if merge not in self.running or commit.startswith("c") or commit == "none":
                    raise rc.NoAnswer("no")
                return ""
            case ("git", "-C", _, "diff", *_):
                return self.changed
            case ("git", "-C", _, "ls-tree", *_):
                return "services/caddy\nservices/monitoring\nservices/monitoring-agent\n"
            case ("git", *_):
                return ""
            case (hactl, "status") if hactl.endswith("hactl"):
                return "".join(f"status {name}\n    record       {commit}, full deploy by somebody, phase done\n" for name, commit in self.hosts.items())
            case (komodo, "stacks") if komodo.endswith("bin/komodo"):
                return json.dumps(self.stacks)
        raise AssertionError(words)

    def fetch(self, url, token):
        self.asked.append(url)
        path = url.removeprefix(f"{FORGE}/api/v1/repos/me/ha-config/")
        if path == "pulls/9":
            return json.dumps(self.pull).encode()
        if path == f"commits/{HEAD}/status":
            return json.dumps(self.checks).encode()
        if path.startswith("issues?"):
            return json.dumps([{"number": 3, "title": "The night fails", "user": {"login": "forgejo-actions"}},
                               {"number": 4, "title": "Mine", "user": {"login": "me"}}]).encode()
        raise rc.NoAnswer("no")


class ReconcileTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root, self.world = Path(directory.name), World()
        self.jobs = self.root / "jobs"

    def job(self, url=STACKS, repo="komodo-app-stacks", name=JOB, card="t_0001", **files):
        folder = self.jobs / name
        folder.mkdir(parents=True)
        (folder / "delivery.json").write_text(json.dumps({"url": url, "branch": "b", "commit": HEAD}))
        (folder / "request.json").write_text(json.dumps({"repo": repo, "mode": "change", "card": card}))
        for file, content in files.items():
            (folder / f"{file}.json").write_text(json.dumps(content))

    def look(self, known=None, now=NOW) -> dict:
        deploys = rc.Deploys(self.root / "projects", self.root / "merge-deploy.json", CLEAN, self.world.run)
        reconciler = rc.Reconciler(self.root / "projects", rc.GitHub(CLEAN, self.world.run), rc.Forgejo(FORGE, "token", "agents", CLEAN, self.world.fetch),
                                   deploys, self.world.run)
        with contextlib.redirect_stderr(io.StringIO()) as self.errors:
            return reconciler.all(rc.delivered(self.jobs, "20200101"), known or {}, now)

    def test_a_github_change_from_open_to_deployed(self):
        self.job()
        self.job(name=LATER, card=None, result={"review": {"risk": "low", "summary": "Fine", "findings": []}})
        self.world.view = view(checks=[{"status": "IN_PROGRESS", "conclusion": ""}, {"conclusion": "SUCCESS"}])
        known = self.look()
        entry = known[STACKS]
        self.assertEqual(("open", "pending", "none", "t_0001", [JOB, LATER], "low"),
                         (entry["state"], entry["ci"], entry["deploy"], entry["card"], entry["jobs"], entry["review"]["risk"]))
        asked = len(self.world.asked)
        self.look(known, NOW + 60)
        self.assertEqual(asked, len(self.world.asked))

        self.world.view = view("MERGED", checks=[{"conclusion": "SUCCESS"}])
        known = self.look(known, NOW + 130)
        self.assertEqual(("merged", "green", "running"), tuple(known[STACKS][name] for name in ("state", "ci", "deploy")))
        self.assertIn("caddy-home", known[STACKS]["deploy_note"])
        late = self.look(known, NOW + 130 + rc.KOMODO_SECONDS)
        self.assertEqual("failed", late[STACKS]["deploy"])
        self.world.stacks[0]["info"]["deployed_hash"] = MERGE[:7]
        known = self.look(known, NOW + 130 + rc.DEPLOY_SECONDS)
        self.assertEqual("done", known[STACKS]["deploy"])
        asked = len(self.world.asked)
        self.look(known, NOW + 1e6)
        self.assertEqual(asked, len(self.world.asked), "a settled one is not asked about again")

    def test_only_what_a_stack_reads_has_to_be_deployed(self):
        self.job()
        self.world.view = view("MERGED")
        self.world.changed = "README.md\n"
        self.assertEqual("none", self.look()[STACKS]["deploy"])

    def test_a_red_run_brings_its_log_once(self):
        self.job()
        self.world.log += "ci\tTest\t2026-01-02T03:04:07.0Z key sk-" + "x" * 30 + "\n"
        self.world.view = view(checks=[{"conclusion": "FAILURE", "detailsUrl": "https://github.com/me/x/actions/runs/55/job/1"}])
        known = self.look()
        self.assertEqual("red", known[STACKS]["ci"])
        self.assertEqual("fine\n##[error]boom\nkey [removed]", known[STACKS]["ci_excerpt"])
        self.look(known, NOW + 200)
        self.assertEqual(1, sum(asked.startswith("gh run view") for asked in self.world.asked))
        self.world.view = view(checks=[{"conclusion": "SUCCESS"}])
        self.assertNotIn("ci_excerpt", self.look(known, NOW + 200)[STACKS])

    def test_an_outage_and_a_stranger_change_nothing(self):
        self.job()
        known = self.look()
        for answer in (rc.NoAnswer("down"), view("MERGED", author="stranger"), {"state": "MERGED"}, [], view("GONE")):
            with self.subTest(answer=answer):
                self.world.view = answer
                after = self.look(known, NOW + 200)
                self.assertEqual("open", after[STACKS]["state"])
                self.assertIn("reconcile:", self.errors.getvalue())

    def test_an_address_elsewhere_is_never_asked(self):
        for number, url in enumerate(("https://github.com/other/komodo-app-stacks/pull/7", "https://evil.example/me/komodo-app-stacks/pull/7",
                                      "http://github.com/me/komodo-app-stacks/pull/7", STACKS + "/../8")):
            self.job(url=url, name=JOB[:-1] + str(number))
        found = self.look()
        self.assertEqual([None] * 4, [entry.get("state") for entry in found.values()])
        self.assertFalse([asked for asked in self.world.asked if asked.startswith(("gh", "https"))])

    def test_a_house_change_is_done_when_every_host_runs_it(self):
        self.job(url=HOUSE, repo="ha-config")
        self.world.pull |= {"state": "closed", "merged": True, "merge_commit_sha": MERGE}
        entry = self.look()[HOUSE]
        self.assertEqual(("merged", "green", "by hand"), (entry["state"], entry["ci"], entry["deploy"]))
        self.assertIn("home, sea", entry["deploy_note"])
        (self.root / "merge-deploy.json").write_text(json.dumps({"items": [{"merge": MERGE, "state": "waiting", "note": "CI runs"}]}))
        self.assertEqual(("waiting", "CI runs"), tuple(self.look()[HOUSE][name] for name in ("deploy", "deploy_note")))
        self.world.hosts["home"] = MERGE[:12]
        self.assertEqual("waiting", self.look()[HOUSE]["deploy"])
        self.world.hosts["sea"] = MERGE[:12]
        self.assertEqual("done", self.look()[HOUSE]["deploy"])

    def test_a_merge_that_was_pushed_counts(self):
        self.job(url=HOUSE, repo="ha-config")
        self.world.pull["state"] = "closed"
        self.assertEqual("closed", self.look()[HOUSE]["state"])
        self.world.running.add(HEAD)
        self.assertEqual("merged", self.look()[HOUSE]["state"])

    def test_a_red_forgejo_run_links_only_to_forgejo(self):
        self.job(url=HOUSE, repo="ha-config")
        self.world.checks = {"total_count": 1, "state": "failure", "statuses": [{"status": "failure", "target_url": "https://evil.example/", "description": "failed after 3m"}]}
        entry = self.look()[HOUSE]
        self.assertEqual(("red", f"{FORGE}/me/ha-config/actions", "failed after 3m"), (entry["ci"], entry["ci_url"], entry["ci_excerpt"]))


class UsageTest(unittest.TestCase):
    def test_the_panel(self):
        with tempfile.TemporaryDirectory() as directory:
            jobs = Path(directory)
            for name, cost, mode, log in ((JOB, 2.0, "change", "worker.log"), (LATER, 0.5, "read", "stream.jsonl"), ("20200101T000000Z-000001", 9, "read", "x")):
                (jobs / name).mkdir()
                (jobs / name / "result.json").write_text(json.dumps({"cost_usd": cost, "mode": mode}))
                (jobs / name / log).write_text('{"type":"assistant"}\nno json "type":"result"\n' + json.dumps(
                    {"type": "result", "usage": {"input_tokens": 10, "cache_creation_input_tokens": 10, "cache_read_input_tokens": 80}}, separators=(",", ":")) + "\n")
            panel, used = usage.spend(jobs, {}, NOW)
            self.assertEqual((2.5, 2.5, 0.8, {"builds": 2.0, "questions": 0.5}), tuple(panel[name] for name in ("week", "month", "cache_hit", "by_kind")))
            (jobs / JOB / "worker.log").unlink()
            self.assertEqual((panel, used), usage.spend(jobs, used, NOW))


class EstateTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name)
        (self.home / "send").write_text('#!/bin/sh\ncat > "$0.$1"\n')
        (self.home / "send").chmod(0o755)
        self.jobs = self.home / ".local/state/agent-dispatch/jobs"
        self.jobs.mkdir(parents=True)
        self.estate = es.Estate({"STATUS_SEND": f"{self.home}/send status", "CARD_COMMAND": f"{self.home}/send card"}, Config("pve", 1, FORGE, PRIVATE), self.home)

    def build(self, name, phase, age=0, **files):
        (self.jobs / name).mkdir()
        (self.jobs / name / "progress.json").write_text(json.dumps({"job": name, "phase": phase, "updated_at": NOW - age}))
        for file, content in files.items():
            (self.jobs / name / f"{file}.json").write_text(json.dumps(content))

    def test_running_and_recent_builds(self):
        self.build(JOB, "done", age=100)
        self.build(LATER, "build", result={"status": "failed"})
        self.build(LATER[:-1] + "c", "build")
        self.build(LATER[:-1] + "d", "done", age=2 * es.DAY)
        self.assertEqual(["build", "failed", "done"], [job["phase"] for job in es.builds(self.jobs, NOW)])

    def test_a_held_lock_is_seen_and_not_taken(self):
        locks = self.home / "locks"
        locks.mkdir()
        for name in ("builder-1", "builder-2"):
            (locks / name).touch()
        self.assertEqual(0, es.held(locks, "builder-[0-9]"))
        with (locks / "builder-1").open() as file:
            self.assertEqual(0, es.held(locks, "builder-[0-9]"))
            subprocess.run(["flock", "-n", str(file.fileno())], pass_fds=[file.fileno()], check=True)
            self.assertEqual(1, es.held(locks, "builder-[0-9]"))

    def test_the_status_arrives(self):
        (self.estate.state / "login.json").write_text(json.dumps({"expires_at": int(NOW + 3.5 * es.DAY)}))
        status = self.estate.look(NOW)
        self.assertTrue(self.estate.send(status))
        got = json.loads((self.home / "send.status").read_text())
        self.assertEqual((1, 3, [0, 1], []), (got["v"], got["login"]["days_left"], got["slots"]["build"], got["pulls"]))
        self.assertEqual({}, es.load(self.estate.state / "pulls.json", {}))

    def test_a_long_status_is_shortened_to_what_the_gate_takes(self):
        status = {"jobs": [], "pulls": [{"url": STACKS, "ci_excerpt": "x" * 3000}] * 50, "infra": [{"diff": "ü" * 60_000, "command": "make"}] * 20}
        raw = es.fit(status)
        self.assertLessEqual(len(raw), es.MAX_STATUS)
        self.assertEqual("make", json.loads(raw)["infra"][0]["command"])

    def test_an_issue_of_a_workflow_becomes_one_card(self):
        self.estate.forgejo = rc.Forgejo(FORGE, "token", "agents", CLEAN, World().fetch)
        self.estate.issue_repos = ["me/ha-config"]
        self.estate.inbox(NOW)
        card = json.loads((self.home / "send.card").read_text())
        self.assertEqual(("issue:ha-config:3", "The night fails"), (card["key"], card["title"]))
        self.assertNotIn("Repo:", card["body"])
        (self.home / "send.card").unlink()
        self.estate.inbox(NOW + 1000)
        self.assertFalse((self.home / "send.card").exists())


class WatcherTest(unittest.TestCase):
    def test_no_watcher_can_start_a_model(self):
        for name in ("estate_status.py", "infra_preview.py", "reconcile.py", "usage.py"):
            text = (ROOT / "scripts/agent" / name).read_text()
            self.assertIsNone(re.search(r"claude|bin/agent-dispatch|\breview-|/hermes", text), name)

    def test_the_program_starts(self):
        with tempfile.TemporaryDirectory() as home:
            done = subprocess.run([ROOT / "scripts/agent/estate_status.py", "--print"], env={"HOME": home, "PATH": os.environ["PATH"]}, capture_output=True, text=True, check=False)
            self.assertEqual(1, done.returncode)
            self.assertIn("no builder is configured", done.stderr)


if __name__ == "__main__":
    unittest.main()
