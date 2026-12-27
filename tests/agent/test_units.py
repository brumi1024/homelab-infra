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
import urllib.parse
import venv
from pathlib import Path

import jinja2
import jinja2.nativetypes
import yaml

ROOT = Path(__file__).resolve().parents[2]
BOX = ROOT / "scripts/agent/box"
VARS = yaml.safe_load((ROOT / "ansible/roles/agent_box/vars/main.yml").read_text())
UNITS = ".config/systemd/user/"
SERVERS = [{"name": "rc-infra", "repo": "infra"}, {"name": "rc-house", "repo": "house", "env_file": True}]
PLUGIN = ROOT / "scripts/agent/hermes"
SKILLS = "notes/config/skills"
FLAGS = {f"agent_box_{name}": True for name in (
    "board", "search_model", "merge_deploy", "infra_preview", "enrichment", "briefing", "hermes_plugin", "hindsight", "cards")}
ZONE = "Europe/London"
BRIEFS = [{"source": "notes/brief.md", "target": ".hermes.md"}]
FILES = {
    "brain": [file for name in ("brain", "brief", "skill", "board", "enrichment", "plugin", "hindsight") for file in VARS[f"agent_box_{name}_files"]]
    + VARS["agent_box_briefing_files"]["brain"],
    "ops": [file for name in ("ops", "merge_deploy", "infra_preview", "cards") for file in VARS[f"agent_box_{name}_files"]] + VARS["agent_box_briefing_files"]["ops"],
}
STARTED = {
    "brain": ["board-dispatch.timer", "qmd.service", "qmd-index.path", "hermes-brief-sync.path", "board.service", "board-triage.timer", "briefing.timer", "hindsight.service"],
    "ops": [*VARS["agent_box_ops_units"], "merge-deploy.timer", "infra-preview.timer", "cards.path", "cards.timer", "briefing-push.timer"],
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
    if "Transient" in words:
        print("yes" if unit.startswith("run-") else "no")
        sys.exit()
    print(f"LoadState={'loaded' if known else 'not-found'}\\nNeedDaemonReload=no" if "--property" not in words else "NeedDaemonReload=no")
    print(f"ActiveState={'active' if active.exists() else 'inactive'}\\nUnitFileState={'enabled' if enabled.exists() else 'disabled'}")
elif verb == "list-units":
    assert words == ["list-units", "--failed", "--plain", "--no-legend"], words
    if (world / "no-manager").exists():
        sys.exit("Failed to connect to bus")
    for unit in sorted(path.name.removeprefix("failed-") for path in world.glob("failed-*")):
        print(unit, "loaded failed failed Some words")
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
# Makes a virtual environment whose pip only writes down what it was told.
PYTHON = f"""#!/bin/sh
[ "$1 $2" = "-m venv" ] || exec '{sys.executable}' "$@"
mkdir -p "$3/bin" && printf '#!/bin/sh\\necho "$@" >> "$WORLD/pip"\\n' > "$3/bin/pip" && chmod +x "$3/bin/pip" && cp "$3/bin/pip" "$3/bin/python"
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
    known = {"inventory_hostname": "ops", "agent_box_remote_control": SERVERS, "agent_box_briefs": BRIEFS, "agent_box_skills": SKILLS, "agent_box_builds": 1, "agent_box_briefing_zone": ZONE, **FLAGS, **variables}
    return environment.from_string((BOX / name).read_text()).render(known)


def units(side: str) -> dict[str, str]:
    found = {Path(file["dest"]).name: render(file["src"]) for file in FILES[side] if file["dest"].startswith(UNITS)}
    if side == "ops":
        found |= {f"{server['name']}.service": render("remote-control.service.j2", agent_box_server=server) for server in SERVERS}
    return found


class FilesTest(unittest.TestCase):
    def test_every_file_is_installed_once_and_only_a_template_is_rendered(self):
        installed = [file["src"] for files in FILES.values() for file in files] + ["remote-control.service.j2"]
        there = [os.path.relpath(path, BOX) for folder in (BOX, PLUGIN) for path in folder.rglob("*") if path.is_file() and "__pycache__" not in path.parts]
        self.assertEqual(sorted(installed), sorted(there))
        for name in there:
            if not name.endswith(".j2"):
                self.assertEqual((BOX / name).read_text(), render(name), name)

    def test_a_script_comes_after_the_module_that_it_cannot_start_without(self):
        importers = {"forgejo_client": {"merge_deploy.py", "cards.py"}, "plain_text": {"cards.py"}, "cards": {"estate_status.py"}, "cards_read": {"briefing.py"}}
        for module, wanted in importers.items():
            for side in VARS["agent_box_files"].values():
                names = [Path(file["src"]).name for file in side]
                if f"{module}.py" in names:
                    found = {name for name, file in zip(names, side, strict=True) if name.endswith(".py")
                             and re.search(rf"^\s*(?:from|import) {module}\b", (ROOT / "scripts" / file["src"]).read_text(), re.MULTILINE)}
                    self.assertEqual(wanted, found, module)
                    self.assertLess(names.index(f"{module}.py"), min(map(names.index, found)), module)

    def test_the_search_without_the_model_loads_none(self):
        for name in ("qmd.service.j2", "qmd-index.service.j2"):
            text = render(name, agent_box_search_model=False)
            self.assertIn("Environment=CI=true\n", text)
            self.assertNotIn("embed", text)
            self.assertNotIn("CI=", render(name))

    def test_what_searches_and_remembers_shares_one_limit(self):
        known = units("brain")
        self.assertEqual({"qmd.service", "qmd-index.service", "hindsight.service"}, {name for name, text in known.items() if "\nSlice=knowledge.slice\n" in text})
        self.assertIn("\nMemoryMax=3G\n", known["knowledge.slice"])
        self.assertIn("\nMemoryMax=1280M\n", known["hindsight.service"])

    def test_they_see_no_key_of_the_gate_and_postgres_has_no_socket_for_others(self):
        known = units("brain")
        for name in ("qmd.service", "qmd-index.service", "hindsight.service"):
            self.assertIn("/etc/agent-box", re.search(r"^InaccessiblePaths=(.*)$", known[name], re.MULTILINE)[1].split(), name)
        [address] = re.findall(r'"HINDSIGHT_API_DATABASE_URL=(\S+)"', known["hindsight.service"])
        # As Hindsight reads it: an empty value would be dropped, and Postgres takes a blank one for no socket.
        settings = dict(urllib.parse.parse_qsl(address.partition("?")[2]))
        self.assertEqual((" ", "127.0.0.1"), (settings["unix_socket_directories"], settings["listen_addresses"]))

    def test_hindsight_repeats_little_and_answers_briefly(self):
        settings = dict(re.findall(r"(HINDSIGHT_API_\w+)=(\S+)", units("brain")["hindsight.service"]))
        self.assertEqual("1", settings["HINDSIGHT_API_LLM_MAX_RETRIES"])
        # It refuses to start with less than the 3000 signs of a piece of text.
        self.assertTrue(3000 < int(settings["HINDSIGHT_API_RETAIN_MAX_COMPLETION_TOKENS"]) <= 8000)

    def test_the_briefing_is_made_and_fetched_in_the_same_zone(self):
        for zone in (ZONE, yaml.safe_load((ROOT / "ansible/roles/agent_box/defaults/main.yml").read_text())["agent_box_briefing_zone"]):
            times = [re.findall(r"^OnCalendar=(.*)$", render(name, agent_box_briefing_zone=zone), re.MULTILINE) for name in ("briefing.timer.j2", "briefing-push.timer.j2")]
            self.assertEqual([[f"*-*-* 08:00 {zone}"], [f"*-*-* 08:10 {zone}"]], times)

    def test_every_box_that_installs_with_pip_has_what_ansible_needs_for_it(self):
        def modes(tasks: list[dict], here: frozenset[str]) -> set[str]:
            """The boxes on which one of these tasks, or of those that they import, uses pip."""
            found = set()
            for task in tasks:
                there = here & set(re.findall(r"agent_box_mode == '(\w+)'", str(task.get("when", ""))) or here)
                found |= there if "ansible.builtin.pip" in task else set()
                found |= modes(task.get("block", []), there)
                if name := task.get("ansible.builtin.import_tasks"):
                    found |= modes(yaml.safe_load((ROOT / "ansible/roles/agent_box/tasks" / name).read_text()), there)
            return found

        using = modes([{"ansible.builtin.import_tasks": "main.yml"}], frozenset(FILES))
        self.assertEqual({"brain", "ops"}, using)
        for mode in using:
            self.assertLessEqual({"python3-packaging", "python3-venv"}, set(VARS["agent_box_packages"][mode]), mode)

    def test_every_started_unit_is_installed_and_starts_an_installed_service(self):
        for side, started in STARTED.items():
            with self.subTest(side):
                known = units(side)
                self.assertLessEqual(set(started), set(known))
                self.assertEqual({name for name in known if name.endswith((".timer", ".path"))}, {name for name in started if not name.endswith(".service")})
                self.assertLessEqual({Path(name).stem + ".service" for name in started}, set(known))

    def test_every_program_of_a_unit_is_there(self):
        for side in FILES:
            programs = {f"%h/{file['dest']}" for file in FILES[side] if file.get("mode") == "0755"}
            programs |= {file["dest"] for file in VARS["agent_box_files"][side]} | {"%h/.local/bin/claude"}
            for name, text in units(side).items():
                for program in re.findall(r"^Exec\w+=[-@:+!|]*(\S+)", text, re.MULTILINE):
                    with self.subTest(unit=name, program=program):
                        if program == "%h/.local/share/hindsight/venv/bin/hindsight-api":
                            continue
                        checkout = program.removeprefix("%h/projects/homelab-infra/")
                        if checkout != program:
                            self.assertTrue(os.access(ROOT / checkout, os.X_OK))
                        elif not program.startswith("/usr/bin/"):
                            self.assertIn(program, programs)

    def test_the_dispatcher_for_issues_comes_with_its_switch_and_nothing_calls_it(self):
        expression = jinja2.nativetypes.NativeEnvironment(undefined=jinja2.StrictUndefined).from_string(VARS["agent_box_root_files"])
        for side in FILES:
            for on in (False, True):
                files = expression.render(VARS, agent_box_mode=side, agent_box_card_dispatch=on)
                self.assertEqual([*VARS["agent_box_files"][side], *(VARS["agent_box_card_dispatch_files"] if on and side == "ops" else [])], files)
        self.assertIs(False, yaml.safe_load((ROOT / "ansible/roles/agent_box/defaults/main.yml").read_text())["agent_box_card_dispatch"])
        naming = {str(path.relative_to(ROOT)) for folder in ("ansible/roles", "ansible/playbooks", "scripts") for path in (ROOT / folder).rglob("*")
                  if path.is_file() and "__pycache__" not in path.parts and b"card_dispatch" in path.read_bytes()}
        self.assertEqual({"ansible/roles/agent_box/defaults/main.yml", "ansible/roles/agent_box/vars/main.yml", "scripts/agent/card_dispatch.py"}, naming)

    def test_cards_become_issues_only_with_the_switch(self):
        self.assertIs(False, yaml.safe_load((ROOT / "ansible/roles/agent_box/defaults/main.yml").read_text())["agent_box_cards"])
        self.assertIn("\nEnvironment=BOARD_DISPATCH_CARDS=1\n", render("board-dispatch.service.j2"))
        for flags in ({"agent_box_cards": False}, {"agent_box_board": False}):
            self.assertNotIn("CARDS", render("board-dispatch.service.j2", **flags))
        environment = jinja2.nativetypes.NativeEnvironment(undefined=jinja2.StrictUndefined)
        for name in ("agent_box_home_files", "agent_box_units"):
            for on in (False, True):
                found = environment.from_string(VARS[name]["ops"]).render({**VARS, **FLAGS, "agent_box_cards": on})
                self.assertEqual(on, "cards.timer" in str(found), name)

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

    def test_the_gate_may_read_the_briefing_only_where_there_is_one(self):
        environment = jinja2.Environment(trim_blocks=True, undefined=jinja2.StrictUndefined)
        rules = environment.from_string((ROOT / "ansible/roles/agent_box/templates/sudoers.j2").read_text())
        listed = environment.from_string(VARS["agent_box_sudo_rules"]["brain"]["mirror"])
        for flag in (True, False):
            known = {"agent_box_mode": "brain", "agent_box_remove_agent": True, "agent_box_briefing": flag}
            lines = re.findall(r"^mirror ALL=(.*)$", rules.render(known), re.MULTILINE)
            self.assertEqual(lines, yaml.safe_load(listed.render(known)))
            self.assertEqual(flag, "(hermes) NOPASSWD: /usr/local/bin/briefing --read" in lines)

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
        shutil.copytree(PLUGIN, self.world / "scripts/agent/hermes")
        for name, text in (("systemctl", SYSTEMCTL), ("runuser", RUNUSER), ("python3", PYTHON)):
            (self.world / "bin" / name).write_text(text)
            (self.world / "bin" / name).chmod(0o755)
        (self.world / "ansible/playbooks/test.yml").write_text(PLAYBOOK)
        (self.world / "model").write_text("numbers")
        self.model = {"url": (self.world / "model").as_uri(), "checksum": "sha256:" + hashlib.sha256(b"numbers").hexdigest()}
        self.memory = {"url": self.world.as_uri(), "files": [{"src": "model", "dest": "model.onnx", "checksum": self.model["checksum"]}]}

    def play(self, side: str, *options: str, parts: tuple[str, ...] = ("home",), **more: object) -> tuple[int, list[str], str]:
        """The number of changed tasks, what systemctl was told beside a reload, and the output."""
        user = getpass.getuser()
        variables = {
            "world": str(self.world), "parts": parts, "agent_box_mode": side, "agent_box_home": str(self.home), "agent_box_user": {"uid": os.getuid()},
            "agent_box_side": {"user": user}, "agent_box_remote_control": SERVERS if side == "ops" else [], "agent_box_briefs": BRIEFS, "agent_box_skills": SKILLS,
            **FLAGS, "agent_box_embed_model": self.model, "agent_box_hindsight_model": self.memory, "agent_box_briefing_zone": ZONE,
            "ansible_python_interpreter": sys.executable, **more,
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
        (self.world / "failed-mirror-sync.service").touch()
        _, told, output = self.play("ops", parts=("verify_home", "home"))
        self.assertEqual(4, len(self.failures()), self.failures())
        self.assertIn("failed units", self.failures()[-1])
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
        self.assertIn("brain-guard changed", output)
        self.assertTrue((self.home / ".hermes/plugins/brain-guard/__init__.py").is_file())
        self.assertEqual("numbers", (self.home / ".local/share/hindsight/model/model.onnx").read_text())
        [asked] = [line for line in (self.world / "pip").read_text().splitlines() if line.startswith("install")]
        for word in ("--require-hashes", "--only-binary=:all:", f"-r {self.home}/.local/share/hindsight/requirements.txt"):
            self.assertIn(word, asked)
        self.append(self.world / "scripts/agent/box/hindsight/requirements.txt")
        self.assertEqual(["restart hindsight.service"], self.play("brain")[1])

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

    def test_a_first_dry_run_has_no_packaging_yet(self):
        venv.create(self.world / "bare")
        changed, told, output = self.play("brain", "--check", agent_box_search_model=False, ansible_python_interpreter=str(self.world / "bare/bin/python"))
        self.assertGreater(changed, 1)
        self.assertEqual([], told, output)

    def test_a_failed_unit_of_the_user_is_told(self):
        def told(*failed: str) -> list[str]:
            for unit in failed:
                (self.world / f"failed-{unit}").touch()
            self.play("ops", parts=("verify_user_units",))
            return self.failures()

        self.assertEqual([], told())
        # A single job, and the report that fails with this very check.
        self.assertEqual([], told("run-1.service", "homelab-maint.service"))
        [one] = told("qmd-index.service", "hermes-gateway.service")
        self.assertTrue(one.endswith(": hermes-gateway.service, qmd-index.service"), one)
        (self.world / "no-manager").touch()
        self.assertIn("does not answer", told()[0])

    def test_a_plugin_that_hermes_does_not_use_is_told(self):
        file = self.home / ".hermes/config.yaml"
        file.parent.mkdir(parents=True)
        on = "secret: test-secret\nplugins:\n  enabled: [other, brain-guard]\n"
        for text, wanted in (
            (on + "delegation: {backend: notes-readers}\n", []),
            (on + "agent: {disabled_toolsets: [delegation]}\ndelegation:\n", []),
            (on + "delegation: {backend: default}\nagent:\n", ["past brain-guard"]),
            (on, ["past brain-guard"]),
            (on + "  disabled: [brain-guard]\ndelegation: {backend: notes-readers}\n", ["does not turn it on"]),
            ("secret: test-secret\nplugins:\ndelegation: {backend: notes-readers}\n", ["does not turn it on"]),
            ("test-secret", ["does not turn it on", "past brain-guard"]),
            ("plugins: {enabled: brain-guard-old}\nagent: {disabled_toolsets: no-delegation-x}\n", ["does not turn it on", "past brain-guard"]),
            ("secret: test-secret\nother: {test-secret", ["does not turn it on", "past brain-guard"]),
            (None, ["does not turn it on", "past brain-guard"]),
        ):
            with self.subTest(text=text):
                file.unlink(missing_ok=True)
                if text is not None:
                    file.write_text(text)
                output = self.play("brain", "-vvv", parts=("verify_plugin",))[2]
                found = self.failures()
                self.assertEqual(len(wanted), len(found), found)
                for words, one in zip(wanted, found):
                    self.assertIn(words, one)
                self.assertNotIn("test-secret", output + str(found))

    def test_a_box_without_the_extras_gets_none_of_them(self):
        self.play("brain", **{name: False for name in FLAGS}, agent_box_skills="", agent_box_briefs=[])
        there = {str(path.relative_to(self.home)) for path in self.home.rglob("*") if path.is_file()}
        self.assertEqual({file["dest"] for file in VARS["agent_box_brain_files"]}, there)
        self.assertFalse((self.world / "pip").exists())


if __name__ == "__main__":
    unittest.main()
