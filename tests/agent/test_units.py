"""Hermetic tests of what the role agent_box keeps in a home: the files themselves, and the role's own tasks with a fake systemctl."""

from __future__ import annotations

import getpass
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import jinja2
import yaml

ROOT = Path(__file__).resolve().parents[2]
BOX = ROOT / "scripts/agent/box"
VARS = yaml.safe_load((ROOT / "ansible/roles/agent_box/vars/main.yml").read_text())
UNITS = ".config/systemd/user/"
SERVERS = [{"name": "rc-infra", "repo": "infra"}, {"name": "rc-house", "repo": "house", "env_file": True}]
BRIEFS = [{"source": "notes/brief.md", "target": ".hermes.md"}]
FILES = {
    "brain": VARS["agent_box_brain_files"] + VARS["agent_box_brief_files"] + VARS["agent_box_board_files"],
    "ops": VARS["agent_box_ops_files"] + VARS["agent_box_merge_deploy_files"] + VARS["agent_box_infra_preview_files"],
}
STARTED = {
    "brain": ["board-dispatch.timer", "qmd.service", "qmd-index.path", "hermes-brief-sync.path", "board.service"],
    "ops": [*VARS["agent_box_ops_units"], "merge-deploy.timer", "infra-preview.timer"],
}
PRIVATE = re.compile(
    r"(?<![\d.])(?!127\.0\.0\.1(?![\d.]))\d{1,3}(?:\.\d{1,3}){3}(?![\d.])"
    r"|\.ts\.net|-----BEGIN|sk-ant-|ops_eyJ|gh[pousr]_\w{20}|github_pat_|Bearer [\w-]{12}"
)
# Knows the units whose file is in the home, and writes down what would change one.
SYSTEMCTL = """#!/usr/bin/env python3
import os, sys
from pathlib import Path
world = Path(os.environ["WORLD"])
words = [word.strip("'") for word in sys.argv[1:]]
assert words.pop(0) == "--user", words
verb, unit = words[0], (words[1:] or [""])[0]
enabled, active = world / f"enabled-{unit}", world / f"active-{unit}"
known = (world / "home/.config/systemd/user" / unit).is_file()
if verb == "show":
    print(f"LoadState={'loaded' if known else 'not-found'}\\nNeedDaemonReload=no" if "--property" not in words else "NeedDaemonReload=no")
    print(f"ActiveState={'active' if active.exists() else 'inactive'}\\nUnitFileState={'enabled' if enabled.exists() else 'disabled'}")
elif verb == "is-enabled":
    print("enabled" if enabled.exists() else "disabled")
    sys.exit(not enabled.exists())
elif verb == "is-active":
    sys.exit(not active.exists())
else:
    with (world / "calls").open("a") as calls:
        print(verb, unit, file=calls)
    {"enable": enabled, "start": active, "restart": active}.get(verb, world / "reloaded").touch()
"""
RUNUSER = '#!/bin/sh\nshift 3\nexec "$@"\n'
PLAYBOOK = """
- hosts: localhost
  connection: local
  gather_facts: false
  environment: {PATH: "{{ world }}/bin:{{ lookup('env', 'PATH') }}", WORLD: "{{ world }}"}
  tasks:
    - ansible.builtin.set_fact: {agent_box_failures: []}
    - ansible.builtin.include_role: {name: agent_box, tasks_from: "{{ item }}"}
      loop: "{{ parts }}"
    - ansible.builtin.copy: {content: "{{ agent_box_failures | to_json }}", dest: "{{ world }}/failures", mode: "0600"}
      check_mode: false
"""


def render(name: str, **variables: object) -> str:
    """As the role does it."""
    environment = jinja2.Environment(
        trim_blocks=True, keep_trailing_newline=True, undefined=jinja2.StrictUndefined, comment_start_string="<#", comment_end_string="#>"
    )
    known = {"inventory_hostname": "ops", "agent_box_remote_control": SERVERS, "agent_box_briefs": BRIEFS, "agent_box_builds": 1, "agent_box_board": True, "agent_box_search_model": True, **variables}
    return environment.from_string((BOX / name).read_text()).render(known)


def units(side: str) -> dict[str, str]:
    found = {Path(file["dest"]).name: render(file["src"]) for file in FILES[side] if file["dest"].startswith(UNITS)}
    if side == "ops":
        found |= {f"{server['name']}.service": render("remote-control.service.j2", agent_box_server=server) for server in SERVERS}
    return found


class FilesTest(unittest.TestCase):
    def test_every_file_is_installed_once_and_only_a_template_is_rendered(self):
        installed = [file["src"] for files in FILES.values() for file in files] + ["remote-control.service.j2"]
        there = [str(path.relative_to(BOX)) for path in BOX.rglob("*") if path.is_file()]
        self.assertEqual(sorted(installed), sorted(there))
        for name in there:
            if not name.endswith(".j2"):
                self.assertEqual((BOX / name).read_text(), render(name), name)

    def test_the_search_without_the_model_loads_none(self):
        for name in ("qmd.service.j2", "qmd-index.service.j2"):
            text = render(name, agent_box_search_model=False)
            self.assertIn("Environment=CI=true\n", text)
            self.assertNotIn("embed", text)
            self.assertNotIn("CI=", render(name))

    def test_every_started_unit_is_installed_and_starts_an_installed_service(self):
        for side, started in STARTED.items():
            with self.subTest(side):
                known = units(side)
                self.assertLessEqual(set(started), set(known))
                self.assertEqual({name for name in known if name.endswith((".timer", ".path"))}, {name for name in started if name not in ("qmd.service", "board.service")})
                self.assertLessEqual({Path(name).stem + ".service" for name in started}, set(known))

    def test_every_program_of_a_unit_is_there(self):
        for side in FILES:
            programs = {f"%h/{file['dest']}" for file in FILES[side] if file.get("mode") == "0755"}
            programs |= {file["dest"] for file in VARS["agent_box_files"][side]} | {"%h/.local/bin/claude"}
            for name, text in units(side).items():
                for program in re.findall(r"^Exec\w+=[-@:+!|]*(\S+)", text, re.MULTILINE):
                    with self.subTest(unit=name, program=program):
                        checkout = program.removeprefix("%h/projects/homelab-infra/")
                        if checkout != program:
                            self.assertTrue(os.access(ROOT / checkout, os.X_OK))
                        elif not program.startswith("/usr/bin/"):
                            self.assertIn(program, programs)

    def test_every_unit_that_can_make_a_card_knows_where_to(self):
        makers = {
            "claude-login-check.service": BOX / "claude-login-check.j2", "renovate-triage.service": BOX / "renovate-triage",
            "homelab-maint.service": ROOT / "scripts/maint/cards.sh", "estate-status.service": ROOT / "scripts/agent/estate_status.py",
        }
        for name, script in makers.items():
            self.assertIn("CARD_COMMAND", script.read_text(), script)
            self.assertRegex(units("ops")[name], r"(?m)^EnvironmentFile=-?%h/\.config/agent-dispatch/env$", name)

    def test_nothing_private_is_in_a_file(self):
        self.assertRegex("http://192.0.2.7:80", PRIVATE)
        self.assertRegex("box.example.ts.net", PRIVATE)
        for path in BOX.rglob("*"):
            if path.is_file():
                self.assertIsNone(PRIVATE.search(path.read_text()), path.name)

    @unittest.skipUnless(shutil.which("systemd-analyze"), "needs systemd-analyze")
    def test_systemd_accepts_the_units(self):
        for side in FILES:
            with self.subTest(side), tempfile.TemporaryDirectory() as home:
                for name, text in units(side).items():
                    # The programs are not on this machine; another test looks for them.
                    Path(home, name).write_text(re.sub(r"^(Exec\w+=-?)\S+", r"\1/bin/true", text, flags=re.MULTILINE))
                result = subprocess.run(
                    ["systemd-analyze", "--user", "--man=no", "verify", *sorted(str(path) for path in Path(home).iterdir())],
                    env={"PATH": os.environ["PATH"], "HOME": home, "XDG_RUNTIME_DIR": home},
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual((0, ""), (result.returncode, result.stderr))

    @unittest.skipUnless(shutil.which("shellcheck"), "needs shellcheck")
    def test_shellcheck_accepts_the_rendered_scripts(self):
        for name in ("claude-autoupdate.j2", "claude-login-check.j2", "mirror-check.j2"):
            result = subprocess.run(["shellcheck", "--exclude=SC1091", "-"], input=render(name), capture_output=True, text=True, check=False)
            self.assertEqual((0, ""), (result.returncode, result.stdout), name)


class RoleTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.world = Path(directory.name).resolve()
        self.home = self.world / "home"
        for name in ("bin", "home", "ansible/playbooks"):
            (self.world / name).mkdir(parents=True)
        shutil.copytree(BOX, self.world / "scripts/agent/box")
        for name, text in (("systemctl", SYSTEMCTL), ("runuser", RUNUSER)):
            (self.world / "bin" / name).write_text(text)
            (self.world / "bin" / name).chmod(0o755)
        (self.world / "ansible/playbooks/test.yml").write_text(PLAYBOOK)
        (self.world / "model").write_text("numbers")
        self.model = {"url": (self.world / "model").as_uri(), "checksum": "sha256:" + hashlib.sha256(b"numbers").hexdigest()}

    def play(self, side: str, *options: str, parts: tuple[str, ...] = ("home",)) -> tuple[int, list[str], str]:
        """The number of changed tasks, what systemctl was told beside a reload, and the output."""
        user = getpass.getuser()
        variables = {
            "world": str(self.world), "parts": parts, "agent_box_mode": side, "agent_box_home": str(self.home), "agent_box_user": {"uid": os.getuid()},
            "agent_box_side": {"user": user}, "agent_box_remote_control": SERVERS if side == "ops" else [], "agent_box_briefs": BRIEFS, "agent_box_board": True,
            "agent_box_merge_deploy": True, "agent_box_infra_preview": True, "agent_box_search_model": True, "agent_box_embed_model": self.model,
            "ansible_python_interpreter": sys.executable,
        }
        result = subprocess.run(
            [Path(sys.executable).with_name("ansible-playbook"), "-i", "localhost,", "-e", json.dumps(variables), *options,
             self.world / "ansible/playbooks/test.yml"],
            env={**os.environ, "ANSIBLE_ROLES_PATH": str(ROOT / "ansible/roles"), "ANSIBLE_LOG_PATH": "", "ANSIBLE_PIPELINING": "1", "ANSIBLE_LOCALHOST_WARNING": "0"},
            cwd=self.world, capture_output=True, text=True, check=False,
        )
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        calls = self.world / "calls"
        told = calls.read_text().splitlines() if calls.exists() else []
        calls.unlink(missing_ok=True)
        return int(re.search(r"changed=(\d+)", result.stdout)[1]), [call for call in told if call != "daemon-reload "], result.stdout

    def failures(self) -> list[str]:
        return json.loads((self.world / "failures").read_text())

    def append(self, path: Path) -> None:
        with path.open("a") as file:
            file.write("# changed\n")

    def test_ops(self):
        changed, told, _ = self.play("ops", "--check")
        self.assertGreater(changed, 1)
        self.assertEqual(([], []), (told, list(self.home.iterdir())))

        for server in SERVERS:
            (self.world / f"active-{server['name']}.service").touch()
        _, told, output = self.play("ops", parts=("home", "verify_home"))
        servers = ["enable rc-house.service", "enable rc-infra.service"]
        self.assertEqual(sorted([f"{verb} {unit}" for unit in STARTED["ops"] for verb in ("enable", "start")] + servers), sorted(told))
        self.assertIn("systemctl --user restart rc-infra", output)
        self.assertEqual(0o755, (self.home / ".local/bin/mirror-check").stat().st_mode & 0o777)
        self.assertEqual([], self.failures())

        changed, told, output = self.play("ops")
        self.assertEqual((0, []), (changed, told), output)
        self.assertNotIn("restart rc-", output)

        for name in ("remote-control.service.j2", "mirror-sync.timer", "mirror-check.service"):
            self.append(self.world / "scripts/agent/box" / name)
        (self.world / "enabled-mirror-check.timer").unlink()
        _, told, output = self.play("ops", parts=("verify_home", "home"))
        self.assertEqual(3, len(self.failures()), self.failures())
        self.assertEqual(["enable mirror-check.timer", "restart mirror-sync.timer"], sorted(told))
        self.assertIn("systemctl --user restart rc-infra", output)

    def test_brain(self):
        index = self.home / ".config/qmd/index.yml"
        index.parent.mkdir(parents=True)
        index.write_text("collections: {}\n")
        _, told, output = self.play("brain", parts=("home", "verify_home"))
        self.assertEqual(sorted(f"{verb} {unit}" for unit in STARTED["brain"] for verb in ("enable", "start")), sorted(told))
        self.assertIn("The packages of QMD changed", output)
        self.assertEqual("collections: {}\n", index.read_text())
        self.assertEqual([], self.failures())

        self.append(self.world / "scripts/agent/box/qmd.service.j2")
        self.assertEqual([], self.play("brain", "--check")[1])
        self.assertEqual(["restart qmd.service"], self.play("brain")[1])

        # QMD wrote its own choice of models, which would win over that of the unit.
        index.write_text("collections:\n  notes:\n    path: /notes\nmodels:\n  embed: hf:large\n  rerank: hf:larger\nother: 1\n")
        self.assertEqual(["restart qmd.service"], self.play("brain")[1])
        self.assertEqual("collections:\n  notes:\n    path: /notes\nother: 1\n", index.read_text())
        self.assertEqual("numbers", (self.home / ".local/share/qmd/embed.gguf").read_text())
        self.assertEqual((0, []), self.play("brain")[:2])

        # An index run writes down the models of the unit, which is no change to undo.
        own = f"models:\n  embed: {self.home}/.local/share/qmd/embed.gguf\n  generate: /nowhere/generate\n  rerank: /nowhere/rerank\n"
        for rest in ("", "other: 1\n"):
            index.write_text("collections: {}\n" + own + rest)
            self.assertEqual((0, []), self.play("brain")[:2])
            self.assertEqual("collections: {}\n" + own + rest, index.read_text())
        index.write_text("collections: {}\n" + own.replace("/nowhere/rerank", "/nowhere/rerank-large"))
        self.assertEqual(["restart qmd.service"], self.play("brain")[1])
        self.assertEqual("collections: {}\n", index.read_text())


if __name__ == "__main__":
    unittest.main()
