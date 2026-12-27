"""Hermetic tests of the dry runs after a merge: real Git repositories, and a fake `make` or a fake ansible-playbook."""

from __future__ import annotations

import contextlib
import fcntl
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from fnmatch import fnmatchcase
from pathlib import Path
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "scripts/agent"), str(ROOT / "scripts/agent/board")]
import infra_preview as ip  # noqa: E402
import server  # noqa: E402
from build_change import PRIVATE, SECRETS, Phone  # noqa: E402
from progress import Cleaner  # noqa: E402

CLEAN = Cleaner([*SECRETS.values(), *PRIVATE.values(), "attic"])
PROGRAM = ROOT / "scripts/agent/infra_preview.py"
MAP = json.loads((ROOT / ip.MAP).read_text())
RULES = ip.rules((ROOT / ip.MAP).read_text())
BOX = ip.Scope("agent_box", "agent_boxes")
NOW = 1_790_000_000.0
GIT = {
    "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull, "GIT_AUTHOR_NAME": "t", "GIT_COMMITTER_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_EMAIL": "t@example.com",
    "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "maintenance.auto", "GIT_CONFIG_VALUE_0": "false",
}
# Whatever a shell or a service could have set to turn a dry run into a real one.
HOSTILE = {"APPLY": "1", "MAKEFLAGS": " -- APPLY=1", "GNUMAKEFLAGS": "APPLY=1", "MFLAGS": "APPLY=1", "MAKEOVERRIDES": "APPLY=1", "MAKEFILES": "/tmp/evil.mk",
           "EXTRA_VARS": "-e x=1", "ANSIBLE_CHECK_MODE": "0", "OP_SERVICE_ACCOUNT_TOKEN": "op"}
CLEAN_RUN = "\nPLAY RECAP ****\nops    : ok=9    changed=0    unreachable=0    failed=0    skipped=1    rescued=0    ignored=0   \n\n"
CHANGED_RUN = """
PLAY [Apply the agent box role] ****************************************************

TASK [agent_box : Look at something] ***********************************************
ok: [ops]

TASK [agent_box : Install the programs] ********************************************
[WARNING]: Something about Python
ok: [ops] => (item=/usr/local/bin/ops-gate)
--- before: /usr/local/bin/brain-gate
+++ after: /usr/local/bin/brain-gate
@@ -1,2 +1,3 @@
 if true; then
-    card
+        status \x1b[31mred\x1b[0m\u202e
+PLAY RECAP ****

changed: [brain] => (item=/usr/local/bin/brain-gate)

TASK [agent_box : May fail] ********************************************************
fatal: [ops]: FAILED! => {"changed": false, "msg": "expected"}
...ignoring

PLAY RECAP *************************************************************************
brain                      : ok=40   changed=1    unreachable=0    failed=0    skipped=1    rescued=0    ignored=1   
ops                        : ok=50   changed=0    unreachable=0    failed=0    skipped=1    rescued=0    ignored=1   

"""


def git(*words, cwd):
    return subprocess.run(["git", *words], cwd=cwd, env=os.environ | GIT, check=True, capture_output=True, text=True).stdout.strip()


class Told(Phone):
    said: list = []

    def push(self, *words):
        self.said.append(words)


class WorldTest(unittest.TestCase):
    """An origin, a place to merge in, and the clone of the watcher."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        for quiet in (contextlib.redirect_stdout, contextlib.redirect_stderr):
            self.enterContext(quiet(io.StringIO()))
        self.root = Path(folder.name).resolve()
        self.state = self.root / "state"
        self.state.mkdir()
        self.work, self.clone = self.root / "work", self.root / "clone"
        git("init", "-q", "--bare", "-b", "main", "origin.git", cwd=self.root)
        git("clone", "-q", "origin.git", "work", cwd=self.root)
        git("checkout", "-q", "-b", "main", cwd=self.work)
        self.merge("Start", {ip.MAP: json.dumps(MAP), ".gitignore": ".venv\n", "Makefile": "baseline:\n"})
        git("clone", "-q", "origin.git", "clone", cwd=self.root)
        git("checkout", "-q", "--detach", cwd=self.clone)
        self.now, self.answers, self.asked, self.heads = NOW, [], [], []
        Told.said = []

    def merge(self, subject, files, push=True):
        for name, text in files.items():
            (self.work / name).parent.mkdir(parents=True, exist_ok=True)
            (self.work / name).write_text(text)
        git("add", "--all", cwd=self.work)
        git("commit", "-q", "-m", subject, cwd=self.work)
        if push:
            git("push", "-q", "origin", "HEAD:main", cwd=self.work)
        return git("rev-parse", "HEAD", cwd=self.work)

    def make(self, command, folder, _seconds):
        self.asked.append(" ".join(command))
        self.heads.append(git("rev-parse", "HEAD", cwd=folder))
        return self.answers.pop(0) if self.answers else (0, CLEAN_RUN)

    def preview(self, **settings):
        return ip.Preview(ip.Checkout(self.clone), self.state, CLEAN, Told(), make=self.make, clock=lambda: self.now, **settings)

    def run_all(self, **settings):
        """One start of the timer; returns what it ran."""
        self.asked = []
        preview = self.preview(**settings)
        while preview.step():
            pass
        return self.asked

    def entries(self):
        return json.loads((self.state / "entries.json").read_text())

    def test_the_first_pass_only_notes_the_commit(self):
        self.assertEqual([], self.run_all())
        self.assertEqual([], self.entries())
        self.assertEqual([], self.run_all())
        self.assertEqual(git("rev-parse", "HEAD", cwd=self.work), json.loads((self.state / "state.json").read_text())["seen"])
        for name in ("state.json", "entries.json"):
            self.assertEqual(0o600, stat.S_IMODE((self.state / name).stat().st_mode))

    def test_merges_of_one_scope_share_a_dry_run_and_an_apply_by_hand_clears_it(self):
        self.run_all()
        self.merge("Words (#3)", {"docs/a.md": "a"})
        self.merge("One (#4)", {"scripts/agent/x.py": "1"})
        last = self.merge("Merge pull request #5 from me/two", {"scripts/deploy/y.py": "1"})
        self.answers = [(0, CHANGED_RUN)]
        self.assertEqual(["make baseline TAGS=agent_box LIMIT=agent_boxes APPLY=0"], self.run_all())
        self.assertEqual([last], self.heads)
        entry, = self.entries()
        self.assertEqual(entry, server.dry_run(entry), "the board takes every field as it is")
        self.assertEqual((last, "agent_box", "agent_boxes", "pending", "make baseline TAGS=agent_box LIMIT=agent_boxes APPLY=1"),
                         tuple(entry[name] for name in ("commit", "tags", "limit", "state", "command")))
        self.assertIn("#4, #5", entry["prompt"])
        self.assertIn("+        status", entry["diff"])
        self.assertEqual(1, len(Told.said))

        self.assertEqual([], self.run_all())
        self.now += ip.QUICK + 1
        self.answers = [(0, CHANGED_RUN)]
        self.assertEqual(1, len(self.run_all()))
        self.assertEqual("pending", self.entries()[0]["state"])
        self.now += ip.QUICK + 1
        self.assertEqual(1, len(self.run_all()))
        self.assertEqual(("clean", "", "", ""), tuple(self.entries()[0][name] for name in ("state", "diff", "command", "prompt")))
        self.assertEqual(1, len(Told.said))
        self.now += ip.DAY + 1
        self.assertEqual([], self.run_all())
        self.assertEqual([], self.entries())

    def test_an_open_entry_is_looked_at_less_often_later(self):
        self.run_all()
        self.merge("One (#4)", {"scripts/agent/x.py": "1"})
        self.answers = [(0, CHANGED_RUN)] * 50
        self.run_all()
        looks = 0
        for _ in range(24 * 12):
            self.now += 300
            looks += len(self.run_all())
        self.assertIn(looks, range(11, 14))

    def test_a_dry_run_that_fails_is_shown_and_tried_again(self):
        self.run_all()
        self.merge("One (#4)", {"ansible/roles/zfs_host/tasks/main.yml": "1"})
        broken = ('TASK [zfs_host : Read] ***\n[ERROR]: Task failed: no route\nfatal: [nas]: UNREACHABLE! => {"msg": "no route"}\n' + CHANGED_RUN
                  + "nas : ok=0    changed=0    unreachable=1    failed=0    skipped=0\nmake: *** [baseline] Error 4\n")
        self.answers = [(2, broken)]
        self.assertEqual(["make baseline TAGS=zfs LIMIT=zfs_hosts APPLY=0"], self.run_all())
        entry, = self.entries()
        self.assertEqual(("failed", "make baseline TAGS=zfs LIMIT=zfs_hosts"), (entry["state"], entry["command"]))
        self.assertTrue(entry["diff"].startswith("brain: 1 changed\nops: 0 changed\nnas: 0 changed, unreachable\n\nTASK [zfs_host : Read]"), entry["diff"])
        self.assertIn("Install the programs", entry["diff"])
        self.assertNotIn("expected", entry["diff"])
        self.assertEqual(4, Told.said[0][3])
        self.now += ip.QUICK + 1
        self.assertEqual([], self.run_all())
        self.now += 6 * ip.HOUR
        self.assertEqual(1, len(self.run_all()))
        self.assertEqual("clean", self.entries()[0]["state"])

    def test_what_only_a_person_runs_becomes_a_notice(self):
        self.run_all()
        self.merge("Core (#8)", {"ansible/roles/komodo_core/tasks/main.yml": "1", "ansible/playbooks/guest.yml": "1"})
        self.assertEqual([], self.run_all())
        found = {entry["tags"]: entry for entry in self.entries()}
        self.assertEqual({"core", "guest"}, set(found))
        self.assertEqual({"by hand"}, {entry["state"] for entry in found.values()})
        self.assertEqual("make upgrade TAGS=core", found["core"]["command"])
        self.assertEqual("ansible/roles/komodo_core/tasks/main.yml", found["core"]["diff"])
        self.now += ip.NOTICE_FOR + 1
        self.assertEqual([], self.run_all())
        self.assertEqual([], self.entries())

    def test_an_unknown_path_looks_at_everything(self):
        self.run_all()
        self.merge("New", {"ansible/roles/new/tasks/main.yml": "1"})
        self.assertEqual(["make baseline APPLY=0"], self.run_all())
        self.merge("Break the map", {ip.MAP: "{", "docs/a.md": "b"})
        self.assertEqual(["make baseline APPLY=0"], self.run_all())

    def test_a_rewritten_main_looks_at_everything(self):
        self.run_all()
        git("commit", "-q", "--amend", "-m", "Other", cwd=self.work)
        git("push", "-q", "--force", "origin", "HEAD:main", cwd=self.work)
        self.assertEqual(["make baseline APPLY=0"], self.run_all())

    def test_only_the_head_of_main_is_checked_out(self):
        self.run_all()
        main = self.merge("One", {"scripts/agent/x.py": "1"})
        git("checkout", "-q", "-b", "other", cwd=self.work)
        other = self.merge("Not merged", {"scripts/agent/x.py": "evil"}, push=False)
        git("push", "-q", "origin", "other", cwd=self.work)
        git("fetch", "-q", "origin", "other:refs/remotes/origin/other", cwd=self.clone)
        git("reset", "-q", "--hard", other, cwd=self.clone)
        (self.clone / "Makefile").write_text("changed by hand")
        (self.clone / ".venv").symlink_to(self.root)
        self.assertEqual(1, len(self.run_all()))
        self.assertEqual([main], self.heads)
        self.assertEqual(("baseline:\n", "1"), ((self.clone / "Makefile").read_text(), (self.clone / "scripts/agent/x.py").read_text()))
        self.assertTrue((self.clone / ".venv").is_symlink())
        with self.assertRaisesRegex(ip.Fault, "not at the head of main"):
            ip.Checkout(self.clone).place(other)

    def test_a_checkout_that_is_not_its_own_is_refused(self):
        self.run_all()
        self.merge("One", {"scripts/agent/x.py": "1"})
        (self.clone / "stray.yml").write_text("a")
        with self.assertRaisesRegex(ip.Fault, "not on main, first stray.yml"):
            self.run_all()
        (self.clone / "stray.yml").unlink()
        self.assertEqual(1, len(self.run_all()))
        git("checkout", "-q", "-B", "mine", cwd=self.clone)
        with self.assertRaisesRegex(ip.Fault, "clone of its own"):
            self.run_all()
        (self.clone / "inner").mkdir()
        self.clone = self.clone / "inner"
        with self.assertRaisesRegex(ip.Fault, "clone of its own"):
            self.run_all()

    def test_pause_holds_everything_and_loses_nothing(self):
        self.run_all()
        self.merge("One", {"scripts/agent/x.py": "1"})
        (self.state / "pause").touch()
        self.assertEqual([], self.run_all())
        (self.state / "pause").unlink()
        self.assertEqual(1, len(self.run_all()))

    def test_the_daily_cap_keeps_a_quarter_for_merges(self):
        self.run_all()
        for number in range(3):
            self.merge(f"One (#{number})", {"scripts/agent/x.py": str(number)})
            self.answers = [(0, CHANGED_RUN)]
            self.assertEqual(1, len(self.run_all(runs=4)))
        self.now += ip.QUICK + 1
        self.assertEqual([], self.run_all(runs=4))
        self.merge("Two", {"scripts/agent/x.py": "x", "ansible/roles/zfs_host/a": "x"})
        self.assertEqual(1, len(self.run_all(runs=4)))
        self.assertEqual([], self.run_all(runs=4))
        self.now += ip.DAY
        self.assertEqual(1, len(self.run_all(runs=4)))

    def test_a_dry_run_that_was_cut_off_is_made_again_and_counts(self):
        self.run_all()
        self.merge("One", {"scripts/agent/x.py": "1"})
        preview = self.preview()
        preview.make = mock.Mock(side_effect=SystemExit)
        with self.assertRaises(SystemExit):
            preview.step()
        self.assertEqual(1, len(json.loads((self.state / "state.json").read_text())["runs"]))
        self.assertEqual(1, len(self.run_all()))

    def test_a_damaged_state_starts_over_with_a_look_at_everything(self):
        self.run_all()
        whole = (self.state / "state.json").read_text()
        for text in ("", "[]", "\xff", '{"v": 1}', whole.replace('"queue": []', '"queue": [{"scope": {"tags": "a b"}, "entry": {}}]'),
                     whole.replace('"seen": "', '"seen": "-')):
            with self.subTest(text[:60]):
                (self.state / "state.json").write_text(text)
                (self.state / "entries.json").write_text("{")
                self.assertEqual(["make baseline APPLY=0"], self.run_all())
                self.assertEqual("clean", self.entries()[0]["state"])
                self.assertTrue((self.state / "state.damaged").exists())

    def test_a_lost_state_is_remembered_while_origin_is_away(self):
        (self.state / "state.json").write_text("{")
        (self.root / "origin.git").rename(self.root / "away")
        preview = self.preview()
        with self.assertRaises(ip.Fault):
            preview.step()
        preview.fail()
        (self.root / "away").rename(self.root / "origin.git")
        self.assertEqual(["make baseline APPLY=0"], self.run_all())

    def test_one_push_after_many_failed_passes(self):
        for _ in range(ip.FAILURES + 3):
            self.preview().fail()
        self.assertEqual(1, len(Told.said))

    def test_the_program_with_a_fake_make(self):
        """The whole program, with a hostile environment, a second start at the same time, and no builder at first."""
        home, bin_ = self.root / "home", self.root / "bin"
        (home / ".config/agent-dispatch").mkdir(parents=True)
        bin_.mkdir()
        (bin_ / "make").write_text(f"#!/bin/sh\nenv > {self.root}/env\necho \"$@\" >> {self.root}/calls\n"
                                   "printf '%b' 'PLAY RECAP *\\nops : ok=1 changed=0 unreachable=0 failed=0\\n'\n")
        (bin_ / "make").chmod(0o755)
        environment = GIT | HOSTILE | {"HOME": str(home), "PATH": f"{bin_}:{os.environ['PATH']}", "INFRA_PREVIEW_CHECKOUT": str(self.clone)}
        state = home / ".local/state/infra-preview"

        def start(**more):
            return subprocess.run([PROGRAM], env=environment | more, capture_output=True, text=True, check=False, timeout=30)

        self.assertIn("no builder is configured", start().stderr)
        (home / ".config/agent-dispatch/builder.env").write_text("BUILDER_HOST=pve\nBUILDER_VMID=1\n")
        self.assertIn("INFRA_PREVIEW_RUNS has to be a number", start(INFRA_PREVIEW_RUNS="many").stderr)
        self.assertEqual((0, ""), ((done := start()).returncode, done.stderr))
        self.merge("One (#4)", {"scripts/agent/x.py": "1"})
        with (state / "lock").open() as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            done = start()
            self.assertEqual((0, "infra-preview: another run is active\n"), (done.returncode, done.stdout))
        self.assertFalse((self.root / "calls").exists())
        self.assertEqual(0, start().returncode)
        self.assertEqual("baseline TAGS=agent_box LIMIT=agent_boxes APPLY=0\n", (self.root / "calls").read_text())
        given = (self.root / "env").read_text()
        self.assertNotRegex(given, r"APPLY|MAKE|MFLAGS|EXTRA_VARS|ANSIBLE_CHECK_MODE=")
        self.assertIn("OP_SERVICE_ACCOUNT_TOKEN=op", given)
        self.assertEqual("clean", json.loads((state / "entries.json").read_text())[0]["state"])
        self.assertEqual(1, start(INFRA_PREVIEW_CHECKOUT=str(self.root)).returncode)


class ApplyTest(unittest.TestCase):
    def scopes(self):
        return [ip.EVERYTHING, *(scope for path in MAP["rules"] for scope in RULES(path["paths"][0]))]

    def test_no_scope_can_carry_an_option(self):
        for words in ({"tags": "a APPLY=1"}, {"tags": "a", "limit": "b;make"}, {"limit": "$(APPLY)"}, {"tags": "a\nb"}, {"tags": None}, {"tags": "-e"},
                      {"by_hand": "bootstrap APPLY=1"}, {"by_hand": "bootstrap TAGS=a APPLY=1"}, {"by_hand": "bootstrap; reboot"}, {"by_hand": "guest", "tags": "a"}):
            with self.subTest(words), self.assertRaises(ValueError):
                ip.Scope(**words)

    def test_no_command_of_a_dry_run_applies(self):
        for scope in self.scopes():
            if scope.by_hand:
                self.assertRaises(ValueError, scope.dry_run)
            else:
                command = scope.dry_run()
                self.assertEqual((["make", "baseline"], ["APPLY=0"]), (command[:2], [word for word in command if "APPLY" in word]))

    def test_the_only_text_that_applies_is_for_a_person(self):
        source = PROGRAM.read_text()
        code = [line.strip() for line in source.split("\n") if "APPLY=1" in line]
        self.assertEqual(2, len(code), code)
        body = source[source.index("def told("):source.index("class Preview")]
        self.assertTrue(all(line in body for line in code))
        self.assertEqual(["dry_run"], re.findall(r"self\.make\(scope\.(\w+)\(\)", source))
        self.assertEqual(1, source.count("self.make("))
        self.assertNotIn("shell=", source)

    def test_the_real_makefile_checks_whatever_the_environment_says(self):
        with tempfile.TemporaryDirectory() as name, mock.patch.dict(os.environ, HOSTILE):
            folder = Path(name)
            shutil.copy(ROOT / "Makefile", folder)
            (folder / "ansible").mkdir()
            program = folder / ".venv/bin/ansible-playbook"
            program.parent.mkdir(parents=True)
            program.write_text('#!/bin/sh\necho "$APPLY|$*"\n')
            program.chmod(0o755)
            for scope in self.scopes():
                if not scope.by_hand:
                    code, output = ip.run_make(scope.dry_run(), folder, 20)
                    self.assertEqual(0, code, output)
                    self.assertRegex(output, r"^0\|-i inventory/hosts\.yml .*playbooks/baseline\.yml --check --diff\n$")
                    self.assertIn(f"--tags {scope.tags}" if scope.tags else "baseline.yml", output)
                    self.assertNotIn("x=1", output)


class MakeTest(unittest.TestCase):
    def test_time_runs_out_for_the_whole_group(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(ip, "GRACE", 0.3):
            script = f"echo 'TASK [slow] ***'; (trap '' TERM; sleep 5) & trap '' TERM; echo $! > {folder}/pid; wait; sleep 5"
            start = time.monotonic()
            code, output = ip.run_make(["sh", "-c", script], Path(folder), 0.3)
            self.assertIsNone(code)
            self.assertLess(time.monotonic() - start, 4)
            state, text = ip.read(code, output, CLEAN, 25)
            self.assertEqual("failed", state)
            self.assertTrue(text.startswith("The dry run was ended after 25 minutes. The last it wrote of was TASK [slow]\n"), text)
            self.assertIn("TASK [slow]", text)
            child = int(Path(folder, "pid").read_text())
            for _ in range(20):
                if not Path(f"/proc/{child}/cmdline").exists() or not Path(f"/proc/{child}/cmdline").read_bytes():
                    break
                time.sleep(0.05)
            else:
                self.fail("a child outlived the dry run")

    def test_a_missing_make_is_a_failure(self):
        code, output = ip.run_make(["/nothing/make"], Path("/"), 1)
        self.assertEqual("failed", ip.read(code, output, CLEAN, 25)[0])


class ReadTest(unittest.TestCase):
    def read(self, output, code=0):
        return ip.read(code, output, CLEAN, 25)

    def task(self, *lines, name="Write"):
        return f"TASK [{name}] ***\n" + "\n".join(lines) + "\n\nchanged: [ops]\n"

    def test_states(self):
        recap = "PLAY RECAP ***\nops : ok=1 changed={} unreachable=0 failed=0\n"
        self.assertEqual("clean", self.read(recap.format(0))[0])
        self.assertEqual("pending", self.read(recap.format(1))[0])
        self.assertEqual("failed", self.read(recap.format(0), 2)[0])
        self.assertEqual("failed", self.read("")[0])
        self.assertEqual("clean", self.read("PLAY [x] ***\nskipping: no hosts matched\n\nPLAY RECAP ***\n\n")[0])
        nobody = "[ERROR]: Specified inventory, host pattern and/or --limit leaves us with no hosts to target.\nmake: *** Error 1\n"
        self.assertEqual(("clean", ""), self.read(nobody, 2))
        self.assertEqual("failed", self.read(f"+{nobody}", 2)[0])

    def test_a_change_reads_like_ansible_wrote_it(self):
        state, text = self.read(CHANGED_RUN)
        self.assertEqual("pending", state)
        self.assertEqual("""brain: 1 changed
ops: 0 changed

TASK [agent_box : Install the programs]
--- before: /usr/local/bin/brain-gate
+++ after: /usr/local/bin/brain-gate
@@ -1,2 +1,3 @@
 if true; then
-    card
+        status red
+PLAY RECAP ****
changed: [brain] => (item=/usr/local/bin/brain-gate)""", text)

    def test_no_secret_gets_through(self):
        github, onepassword, value = "ghp_" + "a1" * 15, "ops_" + "b2" * 30, "c3" * 6
        # Only shaped like a key, and put together here so that no scanner takes it for one.
        begin, end = ("-----{} OPENSSH PRIVATE KEY-----".format(word) for word in ("BEGIN", "END"))
        lines = [f"+a {github} b", f"-{onepassword}", "+ at 100.101.102.103", "+host: box.tail1234.ts.net", "+  in the Attic",
                 f"+{begin}", "+b3BlbnNzaC1rZXk", "+c2VjcmV0", f"+{end}", "+after the key", "+  db_password: 'hunter22'", f"+API_TOKEN={value}",
                 "+token = config.token", "+\x1b]0;title\x07\x9b31mplain\r\x00"]
        text = self.read(self.task(*lines) + CHANGED_RUN)[1]
        for secret in (github, onepassword, "100.101", "ts.net", "ttic", "b3Blbn", "c2Vjc", "hunter22", value, "\x1b", "\x9b", "\r", "\x00", "title"):
            self.assertNotIn(secret, text)
        for kept in ("+after the key", "+  db_password: '[removed]'", "+API_TOKEN=[removed]", "+token = config.token", "changed: [ops]"):
            self.assertIn(kept, text)

    def test_a_long_run_is_cut_and_still_names_every_host_and_task(self):
        tasks = [self.task(*(f"+{'ü' * 300}" for _ in range(400)), name=f"Task {number}") for number in range(12)]
        text = self.read("".join(tasks) + CHANGED_RUN)[1]
        self.assertLessEqual(len(text.encode()), ip.MAX_DIFF)
        self.assertEqual(12, len(re.findall(r"TASK \[Task \d+\]\n(?:\+.*\n)+… \d+ more lines\nchanged: \[ops\]", text)))
        text = self.read("".join(self.task("+a", name=f"Task {number}") for number in range(5000)) + CHANGED_RUN)[1]
        self.assertLessEqual(len(text.encode()), ip.MAX_DIFF)
        self.assertRegex(text, r"… \d+ more tasks$")

    def test_at_most_twenty_entries_and_the_open_ones_first(self):
        with tempfile.TemporaryDirectory() as folder:
            preview = ip.Preview(ip.Checkout(Path(folder)), Path(folder), CLEAN, Phone())
            for number in range(30):
                preview.entries[ip.Scope(f"t{number}")] = ip.Entry("a" * 40, [], "clean" if number % 2 else "pending", "", number, number)
            preview.save()
            shown = json.loads(Path(folder, "entries.json").read_text())
            self.assertEqual((20, ["pending"] * 15 + ["clean"] * 5, "t28"), (len(shown), [entry["state"] for entry in shown], shown[0]["tags"]))


def tags_in(content):
    if isinstance(content, dict):
        found = content.get("tags", [])
        yield from [found] if isinstance(found, str) else found
        content = list(content.values())
    if isinstance(content, list):
        for each in content:
            yield from tags_in(each)


class MapTest(unittest.TestCase):
    """The map against the roles, playbooks and scripts of this repository."""

    @classmethod
    def setUpClass(cls):
        cls.plays = {path.stem: yaml.safe_load(path.read_text()) for path in (ROOT / "ansible/playbooks").glob("*.yml")}
        cls.roles = {path.name for path in (ROOT / "ansible/roles").iterdir() if path.is_dir()}

    def known(self, path):
        return any(fnmatchcase(path, pattern) for rule in MAP["rules"] for pattern in rule["paths"])

    def roles_of(self, playbook):
        text = json.dumps(self.plays[playbook])
        return {role for role in self.roles if f'"{role}"' in text}

    def tags_of(self, playbook):
        found = set(tags_in(self.plays[playbook]))
        for role in self.roles_of(playbook):
            for path in (ROOT / "ansible/roles" / role / "tasks").glob("*.yml"):
                found |= set(tags_in(yaml.safe_load(path.read_text())))
        return found

    def test_every_role_playbook_and_folder_of_scripts_has_a_rule(self):
        paths = [f"ansible/roles/{role}/{path}" for role in self.roles for path in ("tasks/main.yml", "templates/a.j2")]
        paths += [str(path.relative_to(ROOT)) for folder in ("ansible/playbooks", "ansible/inventory/group_vars") for path in (ROOT / folder).iterdir()]
        paths += [f"scripts/{folder.name}/a" for folder in (ROOT / "scripts").iterdir() if folder.is_dir()]
        for path in paths:
            with self.subTest(path):
                self.assertTrue(self.known(path))
        self.assertFalse(self.known("ansible/roles/none_yet/tasks/main.yml"))

    def test_a_role_leads_to_the_playbook_that_has_it(self):
        for role in self.roles:
            for scope in RULES(f"ansible/roles/{role}/tasks/main.yml"):
                with self.subTest(role):
                    playbook = scope.by_hand.split()[0] if scope.by_hand else "baseline"
                    # What both others call has no play of its own.
                    self.assertTrue(role in self.roles_of(playbook) or role == "komodo_api")
                    self.assertEqual(role not in self.roles_of("baseline"), bool(scope.by_hand))

    def test_every_tag_and_group_exists(self):
        targets = set(re.findall(r"^([a-z-]+):", (ROOT / "Makefile").read_text(), re.MULTILINE))
        groups = {name for play in self.plays["baseline"] for name in re.split(r"[:,]", play["hosts"])}
        for rule in MAP["rules"]:
            for scope in ip.rules(json.dumps({"rules": [rule | {"paths": ["*"]}]}))("x"):
                with self.subTest(scope):
                    if scope.by_hand:
                        playbook = scope.by_hand.split()[0]
                        self.assertIn(playbook, targets)
                        tags = re.search(r"TAGS=(\S+)", scope.by_hand)
                        self.assertLessEqual(set(tags[1].split(",")) if tags else set(), self.tags_of(playbook) if tags else set())
                    else:
                        self.assertLessEqual({tag for tag in scope.tags.split(",") if tag}, self.tags_of("baseline"))
                        self.assertLessEqual({tag for tag in scope.tags.split(",") if tag}, self.tags_of("verify"))
                        self.assertLessEqual({name for name in scope.limit.split(",") if name}, groups)

    def test_what_the_role_installs_leads_to_the_role(self):
        variables = yaml.safe_load((ROOT / "ansible/roles/agent_box/vars/main.yml").read_text())
        installed = [f"scripts/{file['src']}" for files in (*variables["agent_box_files"].values(), variables["agent_box_card_dispatch_files"]) for file in files]
        installed += [str(path.relative_to(ROOT)) for path in (ROOT / "scripts/agent/box").rglob("*") if path.is_file()]
        for path in installed:
            self.assertEqual([BOX], RULES(path), path)
        # The jobs run these from the main checkout.
        self.assertFalse([path for path in installed if path.startswith(("scripts/maint/", "scripts/undo/"))])

    def test_words_and_tests_need_nothing(self):
        for path in ("README.md", "docs/board.md", "docs/runbooks/a.md", "tests/agent/a.py", ".github/workflows/ci.yml", "scripts/maint/run.sh",
                     "ansible/roles/builder/tasks/verify.yml"):
            self.assertEqual([], RULES(path), path)
        self.assertEqual(2, len(RULES("ansible/roles/builder/defaults/main.yml")))


if __name__ == "__main__":
    unittest.main()
