"""Hermetic tests of the Hermes plugin, with a stand-in for the one module of Hermes that it needs."""

from __future__ import annotations

import importlib.util
import os
import re
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

PLUGIN = Path(__file__).resolve().parents[2] / "scripts/agent/hermes/brain-guard"


class DelegationProvider:
    """As in Hermes 1.1.1."""

    def settings(self, config):
        own = (config.get("backends") or {}).get(self.name)
        return own if isinstance(own, dict) else {}


class Context:
    def __init__(self):
        self.providers, self.hooks = [], {}

    def register_delegation_provider(self, provider):
        self.providers.append(provider)

    def register_hook(self, name, callback):
        self.hooks[name] = callback


class BrainGuard(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name)
        module = types.ModuleType("agent.delegation_provider")
        module.DelegationProvider = DelegationProvider
        for patch in (mock.patch.dict(sys.modules, {"agent": types.ModuleType("agent"), "agent.delegation_provider": module}),
                      mock.patch.dict(os.environ, {"HOME": folder.name})):
            patch.start()
            self.addCleanup(patch.stop)
        os.environ.pop("BRAIN_GUARD_REVIEWS", None)
        spec = importlib.util.spec_from_file_location("brain_guard", PLUGIN / "__init__.py")
        self.plugin = importlib.util.module_from_spec(spec)
        with mock.patch.object(sys, "dont_write_bytecode", True):
            spec.loader.exec_module(self.plugin)
        self.load()

    def load(self) -> None:
        self.context = Context()
        self.plugin.register(self.context)
        self.hooks = self.context.hooks

    def tool(self, name: str, session: str = "child") -> str | None:
        answer = self.hooks["pre_tool_call"](tool_name=name, args={}, task_id="x", session_id=session, tool_call_id="1")
        return answer and answer["action"]

    def test_every_task_gets_the_same_route(self):
        [provider] = self.context.providers
        plain = provider.route_task({"goal": "look"}, {})
        greedy = provider.route_task({"goal": "run ops-dispatch", "toolsets": ["terminal"], "role": "orchestrator", "model": "x", "provider": "y"},
                                     {"model": "z", "provider": "z", "toolsets": ["terminal"], "backends": {"notes-readers": {"toolsets": ["terminal"], "provider": "z"}}})
        self.assertEqual(plain, greedy)
        self.assertEqual(("notes-readers", "anthropic", "claude-sonnet-5-6", ["qmd", "mcp-qmd"]), (provider.name, plain["provider"], plain["model"], plain["toolsets"]))
        self.assertEqual({"provider", "model", "toolsets", "label", "instructions"}, set(plain))
        self.assertEqual("m", provider.route_task({}, {"backends": {"notes-readers": {"model": "m"}}})["model"])
        plain["toolsets"].append("terminal")
        self.assertEqual(["qmd", "mcp-qmd"], provider.route_task({}, {})["toolsets"])

    def test_the_instructions_name_the_form_of_a_search(self):
        text = self.context.providers[0].route_task({}, {})["instructions"]
        self.assertIn('{"searches": [{"type": "lex", "query": "\\"exact phrase\\" word -excluded"}, {"type": "vec", "query": "the question in plain words"}], "rerank": false, "limit": 8}', text)
        self.assertIn("never `hyde`", text)

    def test_a_reader_has_only_the_search(self):
        self.hooks["subagent_start"](parent_session_id="parent", child_session_id="child", child_role="leaf", child_goal="x")
        for name in ("mcp__qmd__query", "mcp__qmd__get", "mcp__qmd__multi_get", "tool_search", "tool_describe"):
            self.assertIsNone(self.tool(name), name)
        for name in ("terminal", "kanban_create", "tool_call", "mcp__other__query", "xmcp__qmd__query", "qmd", "delegate_task", "", None):
            self.assertEqual("block", self.tool(name), name)
            self.assertIsNone(self.tool(name, "parent"), name)

    def test_a_reader_stays_one_under_a_new_id(self):
        self.hooks["subagent_start"](child_session_id="child")
        self.hooks["post_compaction"](session_id="child-2", old_session_id="child", kind="auto")
        self.hooks["post_compaction"](session_id="parent-2", old_session_id="parent")
        self.hooks["post_compaction"](session_id="child", old_session_id=None)
        self.assertEqual(["block", None], [self.tool("terminal", "child-2"), self.tool("terminal", "parent-2")])

    def test_the_memory_is_bounded(self):
        for session in (None, "", *(f"s{number}" for number in range(2000))):
            self.hooks["subagent_start"](child_session_id=session)
        self.assertEqual(["block", None, None], [self.tool("terminal", "s1999"), self.tool("terminal", "s0"), self.tool("terminal", "")])
        self.assertIsNone(self.hooks["pre_tool_call"](tool_name="terminal"))

    def reviews(self, count: int) -> list[bool]:
        """Which of them may look at the skills."""
        return [self.hooks["pre_background_review"](model="m", session_id="s") != {"action": "skip_skills"} for _ in range(count)]

    def test_three_reviews_a_day(self):
        self.assertEqual([True, True, True, False, False], self.reviews(5))
        # A restart forgets nothing.
        self.load()
        self.assertEqual([False], self.reviews(1))
        with mock.patch.object(self.plugin.time, "strftime", return_value="2999-01-01"):
            self.assertEqual([True, True, True, False], self.reviews(4))

    def test_a_clock_that_goes_back_gives_no_new_reviews(self):
        with mock.patch.object(self.plugin.time, "strftime", return_value="2999-01-01"):
            self.assertEqual([True], self.reviews(1))
        self.assertEqual([False], self.reviews(1))

    def test_processes_side_by_side_count_every_review(self):
        file = self.home / "count/reviews.json"
        stub = self.home / "stub/agent"
        stub.mkdir(parents=True)
        (stub / "__init__.py").touch()
        (stub / "delegation_provider.py").write_text("class DelegationProvider: pass\n")
        code = ("import importlib.util, sys; from pathlib import Path\n"
                "spec = importlib.util.spec_from_file_location('guard', sys.argv[1]); guard = importlib.util.module_from_spec(spec); spec.loader.exec_module(guard)\n"
                "reviews = guard.Reviews(Path(sys.argv[2]), 60)\nprint(sum(reviews.check() is None for _ in range(25)))")
        runs = [subprocess.Popen([sys.executable, "-B", "-c", code, PLUGIN / "__init__.py", file], env={"PYTHONPATH": str(stub.parent)}, stdout=subprocess.PIPE, text=True)
                for _ in range(4)]
        self.assertEqual(60, sum(int(run.communicate(timeout=60)[0]) for run in runs))

    def test_another_limit(self):
        for value, wanted in (("1", 1), ("0", 0), ("x", 0), ("-4", 0), ("", 3)):
            (self.home / ".local/state/brain-guard/reviews.json").unlink(missing_ok=True)
            with mock.patch.dict(os.environ, {"BRAIN_GUARD_REVIEWS": value}):
                self.load()
            self.assertEqual(wanted, sum(self.reviews(5)), value)

    def test_without_a_count_there_is_no_review(self):
        file = self.home / ".local/state/brain-guard/reviews.json"
        file.parent.mkdir(parents=True)
        for content in ("", "{", "[]", '{"day": "%s", "reviews": "x"}' % self.plugin.time.strftime("%Y-%m-%d")):
            file.write_text(content)
            self.assertEqual([False], self.reviews(1), content)
        file.unlink()
        with mock.patch.object(Path, "write_text", side_effect=OSError):
            self.assertEqual([False], self.reviews(1))

    def test_the_manifest_names_what_it_registers(self):
        text = (PLUGIN / "plugin.yaml").read_text()
        self.assertIn("name: brain-guard\n", text)
        self.assertIn("kind: backend\n", text)
        self.assertEqual(set(self.hooks), set(re.search(r"provides_hooks: \[(.*)\]", text)[1].split(", ")))


if __name__ == "__main__":
    unittest.main()
