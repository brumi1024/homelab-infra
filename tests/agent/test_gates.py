"""Hermetic tests of the two gates between the agent boxes: the real scripts with a fake sudo, ssh and hermes."""

from __future__ import annotations

import io
import json
import os
import subprocess
import tarfile
import tempfile
import time
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts/agent"
COMMIT = "a" * 40
JOB = "20260102T030405Z-000001"
SHOW = """#!/usr/bin/env python3
import json, os, sys
print(json.dumps({"words": sys.argv[1:], "stdin": sys.stdin.read(), "env": dict(os.environ)}))
"""
# Like Hermes, which answers a repeated key with the card it already has.
HERMES = """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
world = Path.home() / "cards.json"
cards = json.loads(world.read_text()) if world.exists() else {}
words = sys.argv[1:]
key = next(word.split("=", 1)[1] for word in words if word.startswith("--idempotency-key="))
cards.setdefault(key, {"id": f"t_{len(cards) + 1}", "words": words, "body": sys.stdin.read()})
world.write_text(json.dumps(cards))
print(json.dumps({"id": cards[key]["id"], "status": "triage"}))
"""


class GateTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        for name in ("spool", "mirrors", "home/.local/bin"):
            (self.root / name).mkdir(parents=True)
        self.mirrors = self.root / "mirrors"
        self.write("mirror-repos", "stacks\nnotes\n")
        self.write("home/.local/bin/hermes", HERMES)

    def write(self, name: str, text: str) -> Path:
        path = self.root / name
        path.write_text(text)
        path.chmod(0o755)
        return path

    def install(self, name: str, **paths: Path) -> Path:
        """The script with its fixed paths replaced, because it takes none from its caller."""
        text = (SCRIPTS / name).read_text()
        for old, new in {"PATH=/usr/sbin:/usr/bin:/sbin:/bin": f"PATH='{os.environ['PATH']}'", **paths}.items():
            self.assertIn(old, text)
            text = text.replace(old, str(new))
        return self.write(name, text)

    def run_script(self, script: Path, *words: str, stdin: bytes = b"", request: str | None = None) -> subprocess.CompletedProcess:
        env = {"PATH": os.environ["PATH"], "HOME": str(self.root / "home"), "MIRROR_ROOT": str(self.mirrors)}
        if request is not None:
            env["SSH_ORIGINAL_COMMAND"] = request
        return subprocess.run([script, *words], input=stdin, capture_output=True, env=env, timeout=60)


class OpsGateTest(GateTest):
    def setUp(self):
        super().setUp()
        self.gate = self.install("ops-gate", **{"/usr/bin/sudo": self.write("sudo", SHOW)})

    def test_words_and_input_reach_agent_dispatch(self):
        for request, words in {
            "homelab-infra read --detach": ["homelab-infra", "read", "--detach"],
            f"--job {JOB}": ["--job", JOB],
            "house analyze --detach": ["house", "analyze", "--detach"],
            f"  ha-config   change --resume {JOB} ": ["ha-config", "change", "--resume", JOB],
            "-u root": ["-u", "root"],
        }.items():
            done = self.run_script(self.gate, request=request, stdin=b"look\n")
            seen = json.loads(done.stdout)
            self.assertEqual(["-n", "-u", "agent", "/usr/local/bin/agent-dispatch", *words], seen["words"])
            self.assertEqual("look\n", seen["stdin"])
            self.assertEqual(set(), {name for name in seen["env"] if not name.startswith("__MISE_")} - {"PATH", "LANG", "LC_CTYPE", "PWD", "SHLVL", "_", "__CF_USER_TEXT_ENCODING"})

    def test_hostile_requests_reach_nothing(self):
        for request in (None, "", " ", "   ", "read; id", "read\nid", "read\n", "a\tb", "$(id)", "`id`", "a|b", "a&b", "a>b", "*", "?", "[a]",
                        "~", "../../bin/sh -c id", "--opt=value", "-oProxyCommand=id", "'a'", '"a"', "a\\b", "{a,b}", "é", "a\u00a0b",
                        "a" * 201):
            with self.subTest(request=request):
                done = self.run_script(self.gate, request=request)
                answer = json.loads(done.stdout)
                self.assertEqual((2, "blocked", "usage"), (done.returncode, answer["status"], answer["stop_reason"]))
        self.assertEqual(0, self.run_script(self.gate, request="a" * 200).returncode)


class OpsDispatchTest(GateTest):
    def install_with(self, ssh: str) -> Path:
        return self.install_dispatch(self.write("ssh", ssh))

    def install_dispatch(self, ssh: Path) -> Path:
        text = (SCRIPTS / "ops-dispatch").read_text()
        self.assertIn("/usr/bin/ssh", text)
        return self.write("ops-dispatch", text.replace("/usr/bin/ssh", str(ssh)))

    def test_words_cannot_become_options_of_ssh(self):
        done = self.run_script(self.install_with(SHOW), "-oProxyCommand=id", "--job", JOB, stdin=b"look")
        seen = json.loads(done.stdout)
        self.assertEqual(["-F", "/etc/agent-box/ops.ssh_config", "--", "ops", f"-oProxyCommand=id --job {JOB}"], seen["words"])
        self.assertEqual("look", seen["stdin"])

    def test_the_answer_and_the_exit_code_come_back(self):
        done = self.run_script(self.install_with("#!/bin/sh\necho '{\"status\":\"blocked\"}'\nexit 2\n"), "a", "read")
        self.assertEqual((2, {"status": "blocked"}), (done.returncode, json.loads(done.stdout)))

    def test_an_unreachable_box_is_one_failed_result(self):
        for ssh in ("#!/bin/sh\necho 'a \"quoted\" reason' >&2\nexit 255\n", "#!/bin/sh\necho '{\"half'\nexit 255\n", "#!/bin/sh\nexit 1\n"):
            done = self.run_script(self.install_with(ssh), "--job", JOB)
            answer = json.loads(done.stdout)
            self.assertEqual((1, "failed", "unreachable", None, []),
                             (done.returncode, answer["status"], answer["stop_reason"], answer["job_id"], answer["artifacts"]))
            self.assertEqual(b"", done.stderr)

    def test_the_result_has_the_fields_of_agent_dispatch(self):
        answer = json.loads(self.run_script(self.install_with("#!/bin/sh\nexit 255\n"), "a", "read").stdout)
        gate = json.loads(self.run_script(self.install("ops-gate"), request="").stdout)
        self.assertEqual({"status", "summary", "artifacts", "approval", "followups", "job_id", "session_id", "repo", "mode", "cost_usd",
                          "duration_ms", "stop_reason"}, set(answer))
        self.assertEqual(set(answer), set(gate))


def archive(*members: tuple[tarfile.TarInfo, bytes]) -> bytes:
    packed = io.BytesIO()
    with tarfile.open(fileobj=packed, mode="w") as tar:
        for member, content in members:
            member.size = len(content)
            tar.addfile(member, io.BytesIO(content))
    return packed.getvalue()


def entry(name: str, content: bytes = b"", kind: bytes = tarfile.REGTYPE, link: str = "", mode: int = 0o644) -> tuple[tarfile.TarInfo, bytes]:
    member = tarfile.TarInfo(name)
    member.type, member.linkname, member.mode = kind, link, mode
    return member, content


class PublishTest(GateTest):
    def setUp(self):
        super().setUp()
        self.gate = self.install("brain-gate", **{
            "/var/lib/brain-gate": self.root / "spool", "/etc/agent-box/mirror-repos": self.root / "mirror-repos",
            "/usr/local/bin/mirror-publish": SCRIPTS / "mirror-publish", "128 * 1024 * 1024": "1024 * 1024"})
        self.outside = self.root / "outside"
        self.outside.write_text("untouched")

    def publish(self, *members, commit=COMMIT, repo="stacks", raw: bytes | None = None) -> subprocess.CompletedProcess:
        return self.run_script(self.gate, request=f"publish {repo} {commit}", stdin=archive(*members) if raw is None else raw)

    def assert_refused(self, done: subprocess.CompletedProcess, reason: str) -> None:
        self.assertNotEqual(0, done.returncode)
        self.assertIn(reason, done.stderr.decode())
        self.assertFalse((self.mirrors / "stacks").exists())
        left = [path.name for path in (self.mirrors / ".snapshots").glob("*")] if (self.mirrors / ".snapshots").exists() else []
        self.assertEqual([], left)
        self.assertEqual("untouched", self.outside.read_text())
        self.assertFalse((self.root / "spool/archive").exists())

    def test_a_snapshot_replaces_the_one_before(self):
        self.assertEqual(0, self.publish(entry("a.md", b"one"), entry("docs/b.md", kind=tarfile.SYMTYPE, link="../a.md")).returncode)
        self.assertEqual("one", (self.mirrors / "stacks/docs/b.md").read_text())
        done = self.publish(entry("a.md", b"two"), commit="b" * 40)
        self.assertEqual((0, b""), (done.returncode, done.stdout))
        self.assertEqual("two", (self.mirrors / "stacks/a.md").read_text())
        self.assertEqual("b" * 40, json.loads((self.mirrors / ".state/stacks.json").read_text())["commit"])

    def test_hostile_requests_reach_nothing(self):
        for request in (None, "", "publish", f"publish stacks {COMMIT} x", f"publish  stacks {COMMIT}", f"publish ../stacks {COMMIT}",
                        f"publish -x {COMMIT}", f"publish . {COMMIT}", "publish stacks main", f"publish stacks {COMMIT}\n", f"publish stacks {COMMIT}\nid",
                        f"publish stacks {COMMIT.upper()}", f"publish other {COMMIT}", f"publish stack. {COMMIT}", "card x", "card\n", "Card", "id",
                        "briefing --read", "briefing x", "briefing\n", " briefing", "Briefing", "briefing;id", "cards x", "cards\n", " cards", "Cards", "cards.json", "cards;id",
                        "sh -c id"):
            with self.subTest(request=request):
                self.assertEqual(2, self.run_script(self.gate, request=request, stdin=archive(entry("a"))).returncode)
        self.assertEqual([], list(self.mirrors.iterdir()))

    def test_links_that_lead_out_are_refused(self):
        for link in (str(self.outside), "../../../outside", "/etc/passwd", "sub/../../x"):
            with self.subTest(link=link):
                self.assert_refused(self.publish(entry("a", b"x"), entry("link", kind=tarfile.SYMTYPE, link=link)), "a link leads out")
        chain = (entry("d", kind=tarfile.DIRTYPE, mode=0o755), entry("d/up", kind=tarfile.SYMTYPE, link=".."), entry("out", kind=tarfile.SYMTYPE, link="d/up/../x"))
        self.assert_refused(self.publish(*chain), "a link leads out")

    def test_members_cannot_write_outside(self):
        self.publish(entry("../../../outside", b"changed"), entry("a"))
        self.assertEqual("untouched", self.outside.read_text())
        self.publish(entry(str(self.outside), b"changed"), entry("a"), commit="b" * 40)
        self.assertEqual("untouched", self.outside.read_text())
        self.publish(entry("link", kind=tarfile.SYMTYPE, link=str(self.root)), entry("link/outside", b"changed"), commit="c" * 40)
        self.assertEqual("untouched", self.outside.read_text())
        self.publish(entry("hard", kind=tarfile.LNKTYPE, link=str(self.outside)), entry("hard", b"changed"), commit="d" * 40)
        self.assertEqual("untouched", self.outside.read_text())

    def test_what_is_no_file_is_refused(self):
        self.assert_refused(self.publish(entry("a"), entry("pipe", kind=tarfile.FIFOTYPE)), "no file, folder or link")

    def test_a_locked_folder_cannot_stay_behind(self):
        locked = (entry("d", kind=tarfile.DIRTYPE, mode=0o755), entry("d/pipe", kind=tarfile.FIFOTYPE), entry("d", kind=tarfile.DIRTYPE, mode=0))
        self.assert_refused(self.publish(*locked), "no file, folder or link")

    def test_secrets_are_refused(self):
        self.assert_refused(self.publish(entry("a"), entry("sub/.env", b"X=1")), "secret-shaped")
        self.assert_refused(self.publish(entry("a", b"-----BEGIN OPENSSH " + b"PRIVATE KEY-----\n")), "secret-shaped")

    def test_too_much_is_refused(self):
        self.assert_refused(self.publish(entry("a", b"x" * (1024 * 1024))), "too large")

    def test_a_sparse_file_cannot_claim_more_than_the_limit(self):
        member = tarfile.TarInfo("big")
        member.pax_headers = {"GNU.sparse.major": "1", "GNU.sparse.minor": "0", "GNU.sparse.name": "big", "GNU.sparse.realsize": str(1 << 40)}
        self.assert_refused(self.publish((member, f"1\n{1 << 40}\n0\n".encode().ljust(512, b"\0"))), "")

    def test_an_archive_cut_between_two_files_is_refused(self):
        whole = archive(entry("a", b"x"), entry("b", b"y"))
        for size in (1024, 2048, 2560):
            self.assert_refused(self.publish(raw=whole[:size]), "cut short")
        self.assertEqual(0, self.publish(raw=whole[:3072]).returncode)

    def test_an_archive_is_private_until_it_is_checked(self):
        whole = archive(entry("a", b"x"))
        with subprocess.Popen([SCRIPTS / "mirror-publish", "stacks", COMMIT], stdin=subprocess.PIPE,
                              env=os.environ | {"MIRROR_ROOT": str(self.mirrors)}) as running:
            running.stdin.write(whole[:1024])
            running.stdin.flush()
            for _ in range(200):
                waiting = list((self.mirrors / ".snapshots").glob(".staging.*.tar"))
                if waiting:
                    break
                time.sleep(0.05)
            self.assertEqual([0], [path.stat().st_mode & 0o077 for path in waiting])
            running.stdin.write(whole[1024:])
        self.assertEqual(0, running.returncode)

    def test_what_is_no_archive_is_refused(self):
        for raw in (b"", b"no archive", archive(entry("a", b"x" * 4096))[:2048]):
            with self.subTest(size=len(raw)):
                self.assert_refused(self.publish(raw=raw), "")


class StatusTest(GateTest):
    def setUp(self):
        super().setUp()
        (self.root / "status").mkdir()
        self.gate = self.install("brain-gate", **{"/srv/agent-hub/status": self.root / "status"})

    def send(self, raw: bytes) -> int:
        return self.run_script(self.gate, request="status", stdin=raw).returncode

    def test_a_status_replaces_the_one_before(self):
        for at in (1, 2):
            self.assertEqual(0, self.send(json.dumps({"v": 1, "at": at}).encode()))
        self.assertEqual(["status.json"], [path.name for path in (self.root / "status").iterdir()])
        self.assertEqual(2, json.loads((self.root / "status/status.json").read_text())["at"])
        self.assertEqual(0o644, (self.root / "status/status.json").stat().st_mode & 0o777)

    def test_what_is_no_status_leaves_the_last_one(self):
        good = b'{"v": 1, "at": 1}'
        self.send(good)
        for raw in (b"", b"[]", b"{", good + good, b'{"v": 2, "at": 1}', b'{"v": 1, "at": "1"}', b'{"v": 1, "at": 1, "x": "' + b"a" * 262144 + b'"}'):
            with self.subTest(raw=raw[:30]):
                self.assertEqual(2, self.send(raw))
        self.assertEqual([good], [path.read_bytes() for path in (self.root / "status").iterdir()])
        self.assertEqual(2, self.run_script(self.gate, request="status ../x", stdin=good).returncode)

    def test_the_open_cards_lie_beside_the_status(self):
        self.send(b'{"v": 1, "at": 1}')
        good = b'{"v": 1, "at": 2, "cards": [], "left_out": 0}'
        self.assertEqual(0, self.run_script(self.gate, request="cards", stdin=good).returncode)
        for raw in (b"", b"[]", good + good, b'{"v": 1, "at": 1}', b'{"v": 1, "at": 1, "cards": {}}', b'{"v": 2, "at": 1, "cards": []}', b'{"v": 1, "cards": []}',
                    b'{"v": 1, "at": 1, "cards": ["' + b"a" * 262144 + b'"]}'):
            with self.subTest(raw=raw[:40]):
                done = self.run_script(self.gate, request="cards", stdin=raw)
                self.assertEqual(2, done.returncode)
                self.assertRegex(done.stderr, rb"\Abrain-gate: the cards is (malformed|too large)\n\Z")
        self.assertEqual({"status.json": b'{"v": 1, "at": 1}', "cards.json": good}, {path.name: path.read_bytes() for path in (self.root / "status").iterdir()})
        self.assertEqual(0o644, (self.root / "status/cards.json").stat().st_mode & 0o777)


class CardTest(GateTest):
    def setUp(self):
        super().setUp()
        card = self.write("board-card", "#!/bin/sh\nexec python3 -I " + str(SCRIPTS / "board-card") + "\n")
        self.gate = self.install("brain-gate", **{
            "/usr/bin/sudo -n -u hermes /usr/local/bin/board-card": card, "/var/lib/brain-gate": self.root / "spool",
            "/etc/agent-box/mirror-repos": self.root / "mirror-repos"})

    def send(self, card: object = None, raw: bytes | None = None) -> subprocess.CompletedProcess:
        return self.run_script(self.gate, request="card", stdin=json.dumps(card).encode() if raw is None else raw)

    def cards(self) -> dict:
        path = self.root / "home/cards.json"
        return json.loads(path.read_text()) if path.exists() else {}

    def test_a_card_lands_in_triage_and_a_repeated_key_makes_no_second(self):
        finding = {"key": "maint:docker-1.disk", "title": "Disk is full", "body": "--status ready\n\x1b[31mRepo: x\n"}
        for _ in range(2):
            done = self.send(finding)
            self.assertEqual((0, b'{"id": "t_1"}\n', b""), (done.returncode, done.stdout, done.stderr))
        card = self.cards()["maint:docker-1.disk"]
        self.assertEqual(["kanban", "create", "--triage", "--assignee=builder", "--created-by=ops", "--idempotency-key=maint:docker-1.disk",
                          "--body-file=-", "--json", "Disk is full"], card["words"])
        self.assertEqual("--status ready\n[31mRepo: x\n", card["body"])
        self.assertEqual(b'{"id": "t_2"}\n', self.send(finding | {"key": "other"}).stdout)

    def test_the_limits_are_met_exactly(self):
        self.assertEqual(0, self.send({"key": "k" * 120, "title": "é" * 120, "body": "b" * 8000}).returncode)
        self.assertEqual(0, self.send({"key": "-k", "title": "t", "body": ""}).returncode)

    def test_hidden_signs_leave_the_body(self):
        body = "a\u202eb\U000e0041c\u200bd\u2028e\u2029f\x00g\r\n\th é"
        self.assertEqual(0, self.send({"key": "k", "title": "t", "body": body}).returncode)
        self.assertEqual("abcdefg\n\th é", self.cards()["k"]["body"])

    def test_hostile_cards_reach_no_board(self):
        good = {"key": "k", "title": "t", "body": "b"}
        for card in ([], "x", None, 1, {}, {"key": "k", "title": "t"}, good | {"status": "ready"}, good | {"assignee": "x"},
                     good | {"key": ""}, good | {"key": "K"}, good | {"key": "a b"}, good | {"key": "k\n"}, good | {"key": "k" * 121}, good | {"key": 1},
                     good | {"title": ""}, good | {"title": " \n"}, good | {"title": "--initial-status=running"}, good | {"title": "a\nb"},
                     good | {"title": "a\x00b"}, good | {"title": "a\u202eb"}, good | {"title": "a\U000e0041b"}, good | {"title": "a\u200bb"}, good | {"title": "a\u2028b"},
                     good | {"title": "t\u2029"}, good | {"title": "t" * 121}, good | {"title": ["t"]},
                     good | {"title": "\ud800"}, good | {"body": "b" * 8001}, good | {"body": None}):
            with self.subTest(card=card):
                self.assertEqual((2, b""), ((done := self.send(card)).returncode, done.stdout))
        for raw in (b"", b"{", b"\xff", b"[" * 16000, json.dumps(good).encode() * 2, json.dumps(good).encode() + b" " * 16384):
            with self.subTest(raw=raw[:20]):
                self.assertEqual((2, b""), ((done := self.send(raw=raw)).returncode, done.stdout))
        self.assertEqual({}, self.cards())

    def test_a_board_that_lies_or_fails_says_nothing_to_ops(self):
        for hermes in ("#!/bin/sh\necho '{\"id\": \"x; id\"}'\n", "#!/bin/sh\necho hello\n", "#!/bin/sh\necho leak >&2\nexit 2\n", "#!/bin/sh\necho '[]'\n"):
            self.write("home/.local/bin/hermes", hermes)
            done = self.send({"key": "k", "title": "t", "body": "b"})
            self.assertEqual((1, b"", b"brain-gate: the board did not take the card\n"), (done.returncode, done.stdout, done.stderr))


class BriefingTest(GateTest):
    GOOD = {"v": 1, "at": 1700000000, "text": "Two cards wait.\nBoth are \u00e9.", "cards": ["t_0001", "t_a1b2c3d0"]}

    def ask(self, hermes: str) -> subprocess.CompletedProcess:
        """The gate with a sudo that says which command it got, and a hermes that answers with anything."""
        sudo = self.write("sudo", f'#!/bin/sh\n[ "$*" = "-n -u hermes /usr/local/bin/briefing --read" ] || exit 9\n{hermes}\n')
        return self.run_script(self.install("brain-gate", **{"/usr/bin/sudo": sudo}), request="briefing", stdin=b"ignored")

    def answer(self, content: object) -> subprocess.CompletedProcess:
        self.write("answer", content if isinstance(content, str) else json.dumps(content))
        return self.ask(f"cat '{self.root}/answer'")

    def test_the_briefing_comes_out_in_its_known_fields(self):
        for content, wanted in ((self.GOOD, self.GOOD), (self.GOOD | {"more": "secret"}, self.GOOD), ({}, {}), (self.GOOD | {"cards": [], "text": "x" * 1500}, self.GOOD | {"cards": [], "text": "x" * 1500})):
            done = self.answer(content)
            self.assertEqual((0, wanted, b""), (done.returncode, json.loads(done.stdout), done.stderr))
            self.assertEqual(1, done.stdout.count(b"\n"))

    def test_the_script_itself_answers(self):
        done = self.ask(f"exec env BRIEFING_STATE='{self.root}' python3 '{SCRIPTS}/briefing.py' --read")
        self.assertEqual((0, b"{}\n"), (done.returncode, done.stdout))
        self.write("briefing.json", json.dumps(self.GOOD))
        done = self.ask(f"exec env BRIEFING_STATE='{self.root}' python3 '{SCRIPTS}/briefing.py' --read")
        self.assertEqual((0, self.GOOD), (done.returncode, json.loads(done.stdout)))

    def test_what_is_no_briefing_never_leaves(self):
        good = json.dumps(self.GOOD)
        for content in ("", "hello", "[]", "null", "5", good + good, good + "{}", self.GOOD | {"v": 2}, self.GOOD | {"at": "1"}, self.GOOD | {"at": -1}, self.GOOD | {"at": 1.5},
                        self.GOOD | {"text": ""}, self.GOOD | {"text": ["x"]}, self.GOOD | {"text": "x" * 1501}, {"v": 1}, self.GOOD | {"cards": "t_0001"},
                        self.GOOD | {"cards": ["t_0001"] * 9}, self.GOOD | {"cards": ["t_0001\n"]}, self.GOOD | {"cards": ["x\nt_0001"]}, self.GOOD | {"cards": ["../x"]},
                        self.GOOD | {"cards": {"a": "t_0001"}}, good + " " * 16384):
            with self.subTest(content=str(content)[:60]):
                done = self.answer(content)
                self.assertEqual((1, b""), (done.returncode, done.stdout))
                self.assertRegex(done.stderr, rb"\Abrain-gate: the briefing is (malformed|too large)\n\Z")
        for hermes in ("echo leak >&2; exit 1", "yes"):
            done = self.ask(hermes)
            self.assertEqual((1, b""), (done.returncode, done.stdout))
            self.assertNotIn(b"leak", done.stderr)


if __name__ == "__main__":
    unittest.main()
