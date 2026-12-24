"""Hostile and ordinary requests to ops_read.py, which gets checkouts and commands of its own."""

import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/agent/ops_read.py"
sys.path.insert(0, str(SCRIPT.parent))

import ops_read  # noqa: E402

TOKEN = "ops_token_0123456789"
OUTSIDE = "text-from-outside-the-checkout"
RECORDER = """#!/usr/bin/env python3
import json, os, sys
print(json.dumps({"argv": sys.argv, "cwd": os.getcwd(), "env": dict(os.environ)}))
"""


def git(folder, *argv):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *argv], cwd=folder, check=True, capture_output=True)


class OpsRead(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.projects = self.root / "projects"
        for name in ("homelab-infra", "ha-config"):
            checkout = self.projects / name
            checkout.mkdir(parents=True)
            git(checkout, "init", "--quiet", "--initial-branch=main")
            (checkout / "README.md").write_text("first text\n")
            git(checkout, "add", ".")
            git(checkout, "commit", "--quiet", "-m", "first commit")
            (checkout / "README.md").write_text("second text\n")
            git(checkout, "commit", "--quiet", "-am", "second commit")
        (self.root / "outside.txt").write_text(OUTSIDE)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        for path in (self.bin / "gh", self.bin / "make", self.projects / "ha-config/hactl"):
            self.program(path, RECORDER)
        self.env_file = self.root / "env"
        self.env_file.write_text(f'# comment\nexport OP_SERVICE_ACCOUNT_TOKEN="{TOKEN}"\nCARD_COMMAND=ssh brain\n')
        self.environment = {"HOME": str(self.root), "PATH": f"{self.bin}:{os.environ['PATH']}", "HA_HOME_MCP_URL": "https://ha.test/private"}
        with unittest.mock.patch.dict(os.environ, self.environment, clear=True):
            self.server = ops_read.Server(self.projects, self.env_file)

    @staticmethod
    def program(path, body):
        path.write_text(body)
        path.chmod(0o755)

    def ask(self, name, **arguments):
        answer = self.server.call({"name": name, "arguments": arguments})
        return answer.get("isError", False), answer["content"][0]["text"]

    def ok(self, name, **arguments):
        error, text = self.ask(name, **arguments)
        self.assertFalse(error, text)
        return text

    def recorded(self, name, **arguments):
        text = self.ok(name, **arguments)
        self.assertTrue(text.startswith("exit code 0\n"), text)
        return json.loads(text.split("\n", 1)[1])

    def refused(self, name, **arguments):
        error, text = self.ask(name, **arguments)
        self.assertTrue(error, f"{name} {arguments}: {text}")
        self.assertNotIn("ops-read failed", text)
        return text

    def test_git_reads(self):
        self.assertIn("## main", self.ok("git_status", repo="homelab-infra"))
        log = self.ok("git_log", repo="homelab-infra")
        self.assertLess(log.index("second commit"), log.index("first commit"))
        self.assertNotIn("second", self.ok("git_log", repo="homelab-infra", message="FIRST"))
        self.assertNotIn("first", self.ok("git_log", repo="homelab-infra", commits=1))
        self.assertIn("+second text", self.ok("git_log", repo="homelab-infra", commits=1, patch=True, path="README.md"))
        self.assertIn("first commit", self.ok("git_log", repo="homelab-infra", since="2020-01-01"))
        self.assertIn("+second text", self.ok("git_show", repo="homelab-infra", revision="HEAD"))
        self.assertIn("first text", self.ok("git_show", repo="homelab-infra", revision="HEAD~1", path="README.md"))
        self.assertIn("-first text", self.ok("git_diff", repo="homelab-infra", old="HEAD~1", path="README.md"))
        self.assertIn("+first text", self.ok("git_diff", repo="homelab-infra", old="HEAD", new="HEAD~1"))

    def test_what_nobody_committed_stays_unread(self):
        checkout = self.projects / "homelab-infra"
        (checkout / "README.md").write_text(OUTSIDE)
        self.assertNotIn(OUTSIDE, self.ok("git_diff", repo="homelab-infra", old="HEAD"))
        (checkout / "new.txt").write_text(OUTSIDE)
        git(checkout, "stash", "--include-untracked")
        for revision in ("stash", "stash^3", "refs/stash", "HEAD..stash"):
            self.refused("git_show", repo="homelab-infra", revision=revision)
            self.refused("git_log", repo="homelab-infra", revision=revision, patch=True)

    def test_git_takes_no_value_as_an_option_or_a_pattern(self):
        self.program(self.bin / "git", RECORDER)
        for name, more in (("git_log", {}), ("git_show", {"revision": "main"}), ("git_diff", {"old": "main"})):
            call = self.recorded(name, repo="homelab-infra", **more)
            self.assertLess(call["argv"].index("--end-of-options"), call["argv"].index("main" if more else "HEAD"))
            self.assertEqual(call["argv"][-1], "--")
            self.assertIn("core.hooksPath=/dev/null", call["argv"])
            self.assertEqual((call["env"]["GIT_LITERAL_PATHSPECS"], call["env"]["GIT_OPTIONAL_LOCKS"]), ("1", "0"))

    def test_no_value_becomes_an_option_or_leaves_the_checkout(self):
        outside = str(self.root / "outside.txt")
        for value in ("--no-index", "-p", "--output=x", "HEAD:README.md", "", "HEAD\n--all", "HEAD ", "@{-1}", "$(id)", "/dev/null"):
            self.refused("git_log", repo="homelab-infra", revision=value)
            self.refused("git_show", repo="homelab-infra", revision=value)
            self.refused("git_diff", repo="homelab-infra", old=value)
            self.refused("git_diff", repo="homelab-infra", old="HEAD", new=value)
        for value in (outside, "../../outside.txt", "a/../../../outside.txt", "..", "a/..", ":(top)README.md", "-x", "~/x", "", "a\nb", "a\0b"):
            for name, more in (("git_log", {}), ("git_show", {"revision": "HEAD"}), ("git_diff", {"old": "HEAD"})):
                self.refused(name, repo="homelab-infra", path=value, **more)
        for repo in ("..", "../outside", "/", "other", "homelab-infra/", "agentic-notes"):
            self.refused("git_status", repo=repo)
        for value in ("x$(shell id)", "$(id)", "a b", "a;id", "@/etc/passwd", "-v", "a,,b", "a\n", "all:!x", "`id`"):
            self.refused("verify", tags=value)
            self.refused("verify", limit=value)
            self.refused("hactl", check="status", instance=value)

    def test_git_runs_no_program_that_a_checkout_names(self):
        checkout, mark = self.projects / "homelab-infra", self.root / "ran"
        self.program(self.bin / "mark", f"#!/bin/sh\ntouch {mark}\n")
        (checkout / ".gitattributes").write_text("*.md diff=evil\n")
        for key in ("diff.evil.textconv", "diff.evil.command", "diff.external", "core.fsmonitor", "core.pager"):
            git(checkout, "config", key, str(self.bin / "mark"))
        mark.unlink(missing_ok=True)
        self.ok("git_status", repo="homelab-infra")
        self.ok("git_log", repo="homelab-infra", patch=True)
        self.ok("git_show", repo="homelab-infra", revision="HEAD")
        self.ok("git_diff", repo="homelab-infra", old="HEAD~1")
        self.assertFalse(mark.exists())

    def test_arguments_must_fit(self):
        self.refused("shell", command="id")
        self.refused("run", repo="homelab-infra", argv=["id"])
        self.refused("git_status")
        self.refused("git_status", repo="homelab-infra", extra="x")
        self.refused("git_status", repo=["homelab-infra"])
        for value in (0, 101, -1, True, "5", 1.5):
            self.refused("git_log", repo="homelab-infra", commits=value)
        self.refused("git_log", repo="homelab-infra", patch="yes")
        self.refused("git_log", repo="homelab-infra", since="yesterday")
        self.refused("hactl", check="deploy")
        self.refused("hactl", check="drift", fast=True)

    def test_github(self):
        call = self.recorded("github", repo="homelab-infra", show="pr_list", state="open", author="app/renovate", search="valkey 9.1")
        self.assertEqual(call["cwd"], str(self.projects / "homelab-infra"))
        self.assertEqual(call["argv"][1:3], ["pr", "list"])
        self.assertEqual(call["argv"][-3:], ["--state=open", "--author=app/renovate", "--search=valkey 9.1"])
        self.assertEqual(self.recorded("github", repo="homelab-infra", show="pr_diff", number=7)["argv"][1:], ["pr", "diff", "7"])
        self.refused("github", repo="homelab-infra", show="pr_view")
        self.refused("github", repo="homelab-infra", show="pr_list", number=7)
        self.refused("github", repo="homelab-infra", show="pr_view", number=7, state="open")
        self.refused("github", repo="homelab-infra", show="issue_list", state="merged")
        self.refused("github", repo="homelab-infra", show="pr_merge", number=7)
        self.refused("github", repo="homelab-infra", show="pr_list", author="--web")
        for value in ("x) OR (repo:other/private", "repo:other/private", "org:other", "(x)", '"x"', "--web"):
            self.refused("github", repo="homelab-infra", show="pr_list", search=value)
        self.refused("github_releases", repository="owner/name")
        self.program(self.bin / "gh", "#!/bin/sh\necho PRIVATE\n")
        self.refused("github_releases", repository="owner/name", tag="v1")
        self.program(self.bin / "gh", RECORDER.replace("print(", 'print("PUBLIC") if sys.argv[1] == "repo" else print('))
        call = self.recorded("github_releases", repository="owner/name", tag="v1.2+3")
        self.assertEqual(call["argv"][1:], ["release", "view", "v1.2+3", "--repo", "owner/name"])
        self.assertEqual(self.recorded("github_releases", repository="owner/.github")["argv"][1:3], ["release", "list"])
        for value in ("owner", "owner/..", "a/b/c", "-R/x", "https://evil.test/x", "owner/name\n"):
            self.refused("github_releases", repository=value)
        self.refused("github_releases", repository="owner/name", tag="--web")

    def test_only_verify_gets_the_credentials_and_no_answer_shows_them(self):
        text = self.ok("verify", tags="dns,ssh_access", limit="docker")
        self.assertNotIn(TOKEN, text)
        call = json.loads(text.split("\n", 1)[1])
        self.assertEqual(call["argv"][1:], ["verify", "TAGS=dns,ssh_access", "LIMIT=docker"])
        self.assertEqual(call["env"]["OP_SERVICE_ACCOUNT_TOKEN"], "[hidden]")
        self.assertEqual(call["env"]["ANSIBLE_DISPLAY_OK_HOSTS"], "false")
        self.assertNotIn("ANSIBLE_DISPLAY_OK_HOSTS", self.recorded("verify", passed=True)["env"])
        for call in (self.recorded("github", repo="homelab-infra", show="pr_list"), self.recorded("hactl", check="validate", instance="home", fast=True)):
            self.assertEqual(set(call["env"]) & {"OP_SERVICE_ACCOUNT_TOKEN", "CARD_COMMAND", "HA_HOME_MCP_URL"}, set())
        self.assertEqual(call["argv"], ["./hactl", "validate", "--instance", "home", "--fast"])

    def test_long_output_and_failure(self):
        self.program(self.bin / "make", "#!/usr/bin/env python3\nprint('begin'); print('x' * 500_000); print('end'); raise SystemExit(2)\n")
        text = self.ok("verify")
        self.assertLessEqual(len(text), ops_read.MAX_TEXT + 100)
        self.assertTrue(text.startswith("exit code 2; only the end"), text[:80])
        self.assertTrue(text.endswith("end\n"))
        self.program(self.bin / "gh", "#!/usr/bin/env python3\nprint('begin'); print('x' * 500_000); print('end')\n")
        text = self.ok("github", repo="homelab-infra", show="pr_diff", number=1)
        self.assertIn("begin", text)
        self.assertNotIn("end\n", text[60:])

    def test_a_command_that_hangs_is_ended_with_its_children(self):
        self.program(self.bin / "gh", f"#!/bin/sh\nsleep 60 &\necho $! > {self.root}/pid\nwait\n")
        started = time.monotonic()
        text = self.server.run("homelab-infra", ["gh"], 1)
        self.assertLess(time.monotonic() - started, 10)
        self.assertTrue(text.startswith("stopped after 1 seconds"), text)
        self.assert_gone(int((self.root / "pid").read_text()))

    def test_ansible_gets_the_time_to_end_its_workers(self):
        self.program(self.bin / "make", f"""#!/usr/bin/env python3
import os, signal, subprocess, sys, time
worker = subprocess.Popen(["sleep", "60"], start_new_session=True)
open("{self.root}/pid", "w").write(str(worker.pid))
signal.signal(signal.SIGTERM, lambda *_: (worker.kill(), sys.exit(1)))
time.sleep(60)
""")
        self.assertTrue(self.server.run("homelab-infra", ["make"], 2).startswith("stopped after 2 seconds"))
        self.assert_gone(int((self.root / "pid").read_text()))

    def test_a_command_that_ignores_the_request_is_killed(self):
        self.program(self.bin / "gh", "#!/bin/sh\ntrap '' TERM\nwhile :; do sleep 1; done\n")
        with unittest.mock.patch.object(ops_read, "GRACE", 1):
            self.assertTrue(self.server.run("homelab-infra", ["gh"], 1).startswith("stopped after 1 seconds"))
        self.assertIsNotNone(self.server.child.poll())

    def assert_gone(self, pid):
        for _ in range(50):
            state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
            if not state or state.startswith("Z"):
                return
            time.sleep(0.1)
        self.fail("a child is still running")

    def start(self):
        return subprocess.Popen([sys.executable, "-I", str(SCRIPT), "--projects", str(self.projects), "--env-file", str(self.env_file)],
                                env=self.environment, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def test_protocol(self):
        lines = ["no json", json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"})]
        lines += [json.dumps({"jsonrpc": "2.0", "id": number, "method": method, "params": params}) for number, (method, params) in enumerate((
            ("initialize", {"protocolVersion": "2025-06-18"}), ("tools/list", {}), ("resources/list", {}),
            ("tools/call", {"name": "git_status", "arguments": {"repo": "homelab-infra"}}), ("tools/call", {"name": "call", "arguments": {}})))]
        with self.start() as process:
            out, err = process.communicate("\n".join(lines) + "\n", timeout=30)
        replies = [json.loads(line) for line in out.splitlines()]
        self.assertEqual([reply["id"] for reply in replies], [0, 1, 2, 3, 4], err)
        self.assertEqual(replies[2]["error"]["code"], -32601)
        self.assertIn("## main", replies[3]["result"]["content"][0]["text"])
        self.assertTrue(replies[4]["result"]["isError"])

    def test_the_end_of_the_server_ends_its_command(self):
        self.program(self.bin / "gh", f"#!/bin/sh\necho $$ > {self.root}/pid.new\nmv {self.root}/pid.new {self.root}/pid\nexec sleep 60\n")
        with self.start() as process:
            process.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                            "params": {"name": "github", "arguments": {"repo": "homelab-infra", "show": "pr_list"}}}) + "\n")
            process.stdin.flush()
            for _ in range(100):
                if (self.root / "pid").exists():
                    break
                time.sleep(0.1)
            process.send_signal(signal.SIGTERM)
            self.assertEqual(process.wait(10), 1)
        self.assert_gone(int((self.root / "pid").read_text()))

    def test_the_read_profile_allows_these_tools_and_no_shell(self):
        rules = json.loads((ROOT / "scripts/agent/read.settings.json").read_text())["permissions"]
        self.assertEqual([rule for rule in rules["allow"] if rule.startswith("mcp__ops-read__")], [f"mcp__ops-read__{tool['name']}" for tool in ops_read.TOOLS])
        self.assertFalse([rule for rule in rules["allow"] if re.match("Bash|Skill|Agent|Edit|Write", rule)])
        self.assertLessEqual({"Bash", "Skill", "Agent", "Edit", "Write", "NotebookEdit"}, set(rules["deny"]))
        self.assertTrue(rules["blockReadsOutsideWorkingDirectories"])

    def test_the_checkouts_are_those_of_the_dispatcher(self):
        repos = re.search(r"^readonly repos=\((.*)\)$", (ROOT / "scripts/agent/agent-dispatch").read_text(), re.M)
        self.assertEqual(tuple(repos[1].split()), ops_read.CHECKOUTS)


if __name__ == "__main__":
    unittest.main()
