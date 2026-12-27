"""Hermetic tests: real Git repositories, with the builder, gh and Forgejo's server side faked."""

from __future__ import annotations

import base64
import contextlib
import io
import json
import os
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
import zlib
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts/agent"))
import build_change as bc  # noqa: E402
import pictures  # noqa: E402

JOB, NEXT_JOB = "20260102T030405Z-0a1b2c", "20260102T040506Z-3d4e5f"


def png(shade: int = 0, extra: bytes = b"", size: tuple[int, int] = (2, 2), kind: tuple[int, ...] = (8, 0, 0, 0, 0), rows: bytes | None = None) -> bytes:
    """A small grey picture, with room for what a hostile one would carry."""
    chunk = pictures.chunk
    head = struct.pack(">IIBBBBB", *size, *kind)
    pixels = (b"\0" + bytes([shade]) * size[0]) * size[1] if rows is None else rows
    return pictures.SIGNATURE + chunk(b"IHDR", head) + extra + chunk(b"IDAT", zlib.compress(pixels, 1)) + chunk(b"IEND", b"")


PNG = png()
FAKE_SSH = r"""#!/usr/bin/env bash
# The builder's job control, answering from a directory that a test prepared.
set -eu
read -r _ _ vmid _ _ action job file <<<"${!#}"
printf '%s %s %s %s\n' "$vmid" "$action" "$job" "$file" >>"$FAKE_BUILDER/calls"
if [[ -e "$FAKE_BUILDER/fail-$action" ]]; then
    read -r left code message <"$FAKE_BUILDER/fail-$action"
    if (( left > 0 )); then
        printf '%s %s %s\n' "$(( left - 1 ))" "$code" "$message" >"$FAKE_BUILDER/fail-$action"
        printf 'build-job: %s\n' "$message" >&2
        exit "$code"
    fi
fi
case "$action" in
    submit) cat >"$FAKE_BUILDER/parcel.tar" ;;
    status) cat "$FAKE_BUILDER/state.json" ;;
    fetch) if [[ "$job" == "$FIRST_JOB" || ! -d "$FAKE_BUILDER/out-fix" ]]; then cat "$FAKE_BUILDER/out/$file"; else cat "$FAKE_BUILDER/out-fix/$file"; fi ;;
    tail) cat "$FAKE_BUILDER/tail" ;;
esac
"""
FAKE_GH = r"""#!/usr/bin/env bash
set -eu
printf '%s\0' "$@" >"$FAKE_BUILDER/gh-$2"
case "$2" in
    comment) cat >"$FAKE_BUILDER/gh-comment" ;;
    create) cat >"$FAKE_BUILDER/gh-body"; printf 'https://github.com/owner/stacks/pull/12\n' ;;
    view) cat "$FAKE_BUILDER/gh-state" ;;
esac
"""
FAKE_FORGEJO = r"""#!/usr/bin/env bash
set -eu
while read -r _ new ref; do
    [[ "$ref" == refs/for/main/* ]] || continue
    git update-ref refs/pull/7/head "$new"
    for (( i = 0; i < ${GIT_PUSH_OPTION_COUNT:-0}; i++ )); do
        name=GIT_PUSH_OPTION_$i
        printf '%s\0' "${!name}"
    done >"$FAKE_BUILDER/push-options"
    printf 'Visit the pull request:\n  https://git.example.org/owner/home/pulls/7\n'
done
"""
START = {"AGENTS.md": "Rules.\n", "app/main.py": "print('hello')\n", ".github/workflows/ci.yml": "on: push\n",
         ".forgejo/workflows/ci.yml": "on: push\n"}


class World:
    """A remote repository, the dispatcher's checkout of it, and a builder with prepared answers."""

    def __init__(self, root: Path, github: bool):
        self.root, self.fake, self.jobs = root, root / "fake", root / "jobs"
        host = "github.com/owner/stacks.git" if github else "git.example.org/owner/home.git"
        self.origin, self.checkout, self.copy = root / host, root / "checkout", root / "copy"
        self.env = {"PATH": f"{root / 'bin'}:{os.environ['PATH']}", "HOME": str(root), "FAKE_BUILDER": str(self.fake), "FIRST_JOB": JOB,
                    "GIT_CONFIG_GLOBAL": str(root / "gitconfig"), "GIT_CONFIG_NOSYSTEM": "1"}

    def populate(self):
        for directory in (self.fake / "out", self.jobs, self.root / "bin", self.root / "config", self.origin):
            directory.mkdir(parents=True)
        for name, script in {"ssh": FAKE_SSH, "gh": FAKE_GH}.items():
            self.script(self.root / "bin" / name, script)
        (self.root / "gitconfig").write_text(
            "[user]\nname = Operator\nemail = operator@example.org\n[init]\ndefaultBranch = main\n")
        (self.root / "config/builder.env").write_text(
            "BUILDER_HOST=pve\nBUILDER_VMID=112\nFORGEJO_URL=https://git.example.org/\n")
        self.state(state="finished", result="success", exit_status="0", detail="")
        (self.fake / "gh-state").write_text("OPEN\n")
        self.git("init", "-q", "--bare", cwd=self.origin)
        self.git("config", "receive.advertisePushOptions", "true", cwd=self.origin)
        self.script(self.origin / "hooks/post-receive", FAKE_FORGEJO)
        self.git("clone", "-q", str(self.origin), str(self.copy), cwd=self.root)
        self.write(START)
        self.git("commit", "-q", "-m", "Start")
        self.git("push", "-q", "origin", "HEAD:main")
        self.git("clone", "-q", str(self.origin), str(self.checkout), cwd=self.root)

    def copy_from(self, template: World):
        shutil.copytree(template.root, self.root, symlinks=True)
        for clone in (self.copy, self.checkout):
            config = clone / ".git/config"
            config.write_text(config.read_text().replace(str(template.root), str(self.root)))

    def script(self, path: Path, text: str):
        path.write_text(text)
        path.chmod(0o755)

    def git(self, *words, cwd=None, text=True):
        output = subprocess.run(["git", *words], cwd=cwd or self.copy, check=True, capture_output=True).stdout
        return output.decode().strip() if text else output

    def write(self, files: dict):
        for name, content in files.items():
            path = self.copy / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content if isinstance(content, bytes) else content.encode())
        self.git("add", "-A")

    def patch(self) -> bytes:
        """What the copy has staged, in the form the builder hands over."""
        return self.git("diff", "--cached", "--binary", "--full-index", "--no-renames", "HEAD", text=False)

    def state(self, **fields):
        (self.fake / "state.json").write_text(json.dumps(fields))

    def fail(self, action, times, code, message):
        (self.fake / f"fail-{action}").write_text(f"{times} {code} {message}\n")

    def hand_over(self, patch=None, files=(), to="out", **fields):
        answer = {"status": "ok", "summary": "The page greets.", "title": "Greet the reader", "description": "Says hello.",
                  "checks": [], "check_live": [], "undo": "", "pictures": [], "followups": [], "cost_usd": 1.5} | fields
        out = self.fake / to
        out.mkdir(exist_ok=True)
        (out / "result.json").write_text(json.dumps(answer, ensure_ascii=False))
        if patch is not None:
            (out / "change.patch").write_bytes(patch)
        for number, picture in enumerate(files, 1):
            (out / f"picture-{number}.png").write_bytes(picture)

    def run(self, action="build", job=JOB, resume=None, **fields):
        directory = self.jobs / job
        directory.mkdir(exist_ok=True)
        (directory / "request.json").write_text(json.dumps({"repo": "stacks", "mode": "change", "resume_of": resume} | fields))
        (directory / "prompt").write_text("Greet the reader.")
        output = io.StringIO()
        arguments = ["build_change.py", action, str(directory), str(self.checkout), "--config", str(self.root / "config")]
        with mock.patch.object(sys, "argv", arguments), contextlib.redirect_stdout(output):
            bc.main()
        return json.loads(output.getvalue())

    def refs(self):
        return self.git("for-each-ref", "--format=%(refname)", cwd=self.origin).split("\n")

    def recorded(self, name):
        return (self.fake / name).read_bytes().decode().split("\0")[:-1]

    @property
    def calls(self):
        return [line.split()[1] for line in (self.fake / "calls").read_text().splitlines()]


class Case(unittest.TestCase):
    github = True

    @classmethod
    def setUpClass(cls):
        cls.templates = Path(cls.enterClassContext(tempfile.TemporaryDirectory())).resolve()
        cls.template = World(cls.templates / "template", cls.github)
        with mock.patch.dict(os.environ, cls.template.env):
            cls.template.populate()

    def setUp(self):
        self.world = World(self.templates / self.id().rsplit(".", 1)[1], self.github)
        self.world.copy_from(self.template)
        self.enterContext(mock.patch.dict(os.environ, self.world.env))
        self.enterContext(mock.patch.object(bc, "POLL_SECONDS", 0))
        self.main = self.world.git("rev-parse", "main", cwd=self.world.origin)

    def link(self, path, target):
        """Stage a link, also one that this file system would not take."""
        text = self.world.root / "target"
        text.write_text(target)
        self.world.git("update-index", "--add", "--cacheinfo", f"120000,{self.world.git('hash-object', '-w', str(text))},{path}")

    def assert_refused(self, words, reason="refused"):
        before = self.world.refs()
        result = self.world.run()
        self.assertEqual((result["status"], result["stop_reason"]), ("failed", reason), result)
        self.assertIn(words, result["summary"])
        self.assertEqual(result["artifacts"], [])
        self.assertEqual(self.world.refs(), before)
        self.assertFalse((self.world.fake / "gh-create").exists())
        return result


class GitHub(Case):
    def test_a_change_becomes_one_commit_and_a_pull_request(self):
        self.world.write({"app/main.py": "print('hello, reader')\n", "app/icon.bin": bytes(range(256))})
        self.world.hand_over(self.world.patch(), checks=[{"command": "make test", "outcome": "12 passed"}],
                             check_live=["The page greets."], undo="Revert the commit.", followups=["Greet by name."],
                             uncommitted=["notes.txt"])
        result = self.world.run()
        self.assertEqual(result["status"], "ok", result)
        self.assertEqual(result["artifacts"], [{"kind": "pull_request", "ref": "https://github.com/owner/stacks/pull/12"}])
        self.assertEqual((result["cost_usd"], result["followups"], result["stop_reason"]), (1.5, ["Greet by name."], None))

        branch = f"builder/{JOB}"
        shown = self.world.git("log", "-1", "--format=%P|%an|%ae|%cn|%B", branch, cwd=self.world.origin)
        self.assertEqual(shown, f"{self.main}|Operator|operator@example.org|Operator|Greet the reader\n\nSays hello.")
        self.assertEqual(self.world.git("write-tree"), self.world.git("rev-parse", f"{branch}^{{tree}}", cwd=self.world.origin))
        self.assertIn(branch, self.world.recorded("gh-create"))
        self.assertIn("owner/stacks", self.world.recorded("gh-create"))
        body = (self.world.fake / "gh-body").read_text()
        for part in ("Says hello.", "`make test`: 12 passed", "- [ ] The page greets.", "Revert the commit.", "Greet by name.",
                     "`notes.txt`", f"`{JOB}`", "Nobody has read it yet"):
            self.assertIn(part, body)
        self.assertNotIn("Read these first", body)

    def test_the_builder_gets_the_request_and_a_bundle_and_nothing_else(self):
        self.world.write({"a.txt": "a\n"})
        self.world.hand_over(self.world.patch())
        self.world.run()
        with tarfile.open(self.world.fake / "parcel.tar") as parcel:
            self.assertEqual(parcel.getnames(), ["request.json", "prompt.md", "repo.bundle"])
            self.assertEqual(json.load(parcel.extractfile("request.json")), {"branch": f"builder/{JOB}", "start": "main"})
            self.assertIn("Greet the reader.", parcel.extractfile("prompt.md").read().decode())
            parcel.extract("repo.bundle", self.world.root, filter="data")
        heads = self.world.git("bundle", "list-heads", str(self.world.root / "repo.bundle"))
        self.assertEqual(heads, f"{self.main} refs/heads/main")
        self.assertEqual(self.world.calls[-1], "remove")

    def test_the_checkout_is_left_as_it_was(self):
        self.world.write({"a.txt": "a\n"})
        self.world.hand_over(self.world.patch())
        self.world.run()
        blob = self.world.git("rev-parse", ":a.txt")
        self.assertEqual(self.world.git("status", "--porcelain", cwd=self.world.checkout), "")
        with self.assertRaises(subprocess.CalledProcessError):
            self.world.git("cat-file", "-e", blob, cwd=self.world.checkout)
        self.assertEqual(sorted(p.name for p in (self.world.jobs / JOB).iterdir()),
                         ["builder-job", "change.patch", "delivery.json", "progress.json", "prompt", "request.json", "setup.log", "worker.log"])

    def test_text_is_made_harmless(self):
        self.world.write({"a.txt": "a\n"})
        self.world.hand_over(self.world.patch(), title="Greet\n@someone", description=(
            "Ask @someone.\u202e\x1b[31m\n<img src=http://192.0.2.1/off>\n![x](http://192.0.2.1/off)\n<!-- hidden -->\n"
            "Co-Authored-By: Agent <agent@example.org>"))
        self.world.run()
        body = (self.world.fake / "gh-body").read_text()
        for part in ("@someone", "\u202e", "\x1b", "<img", "![", "<!--", "Co-Authored-By"):
            self.assertNotIn(part, body)
        self.assertEqual(self.world.recorded("gh-create")[9], "Greet @\u200bsomeone")

    def test_names_and_commands_stay_inside_their_code_marks(self):
        self.world.write({"docs/`x`/AGENTS.md": "Rules.\n"})
        self.world.hand_over(self.world.patch(), checks=[{"command": "true` ![x](http://192.0.2.1/off) `", "outcome": "fine"}],
                             uncommitted=["a`<img src=http://192.0.2.1/off>`"])
        self.world.run()
        body = (self.world.fake / "gh-body").read_text()
        for line in ("- `docs/'x'/AGENTS.md` steers an agent", "- `true' ![x](http://192.0.2.1/off) '`: fine",
                     "- `a'<img src=http://192.0.2.1/off>'`"):
            self.assertIn(line, body)

    def test_files_that_act_on_their_own_are_named_first(self):
        self.world.write({"AGENTS.md": "New rules.\n", ".claude/settings.json": "{}\n", "docs/.gitattributes": "* -diff\n"})
        self.world.hand_over(self.world.patch())
        result = self.world.run()
        self.assertIn("Read first: .claude/settings.json, AGENTS.md, docs/.gitattributes", result["summary"])
        self.assertIn("`AGENTS.md` steers an agent", (self.world.fake / "gh-body").read_text())

    def test_ci_files_are_refused(self):
        for name in (".github/workflows/ci.yml", ".github/dependabot.yml", ".Forgejo/workflows/new.yml"):
            with self.subTest(name):
                self.world.git("reset", "-q", "--hard")
                self.world.write({name: "on: pull_request_target\n"})
                self.world.hand_over(self.world.patch())
                self.assert_refused("belongs to CI")

    def test_removing_a_ci_file_is_refused(self):
        self.world.git("rm", "-q", ".github/workflows/ci.yml")
        self.world.hand_over(self.world.patch())
        self.assert_refused("belongs to CI")

    def test_links_out_of_the_repository_are_refused(self):
        # The third climbs out through another link, which its text alone does not show.
        for target in ("/etc/passwd", "../../outside", "top/../outside", "../.git/config", "../.GIT/config", "../..\0/x", ""):
            with self.subTest(target):
                self.world.git("reset", "-q", "--hard")
                self.link("app/top", "..")
                self.link("app/link", target)
                self.world.hand_over(self.world.patch())
                self.assert_refused("app/link is a link that could lead out of the repository")

    def test_a_link_that_was_there_before_is_followed_too(self):
        self.link("app/link", "up/../outside")
        self.world.git("commit", "-q", "-m", "A link that is harmless while up is missing")
        self.world.git("push", "-q", "origin", "HEAD:main")
        self.link("app/up", "..")
        self.world.hand_over(self.world.patch())
        self.assert_refused("app/link is a link that could lead out of the repository")

    def test_a_link_inside_the_repository_is_fine(self):
        (self.world.copy / "app/link").symlink_to("../AGENTS.md")
        self.world.git("add", "-A")
        self.world.hand_over(self.world.patch())
        self.assertEqual(self.world.run()["status"], "ok")

    def test_submodules_are_refused(self):
        self.world.git("update-index", "--add", "--cacheinfo", f"160000,{self.main},library")
        self.world.hand_over(self.world.patch())
        self.assert_refused("adds a submodule")
        self.world.git("reset", "-q", "--hard")
        self.world.write({".gitmodules": "[submodule]\n"})
        self.world.hand_over(self.world.patch())
        self.assert_refused("adds a submodule")

    def test_a_change_too_large_to_review_is_refused(self):
        self.world.write({f"many/{number}.txt": "x\n" for number in range(bc.MAX_FILES + 1)})
        self.world.hand_over(self.world.patch())
        self.assert_refused("ask for less at a time")
        self.world.git("reset", "-q", "--hard")
        self.world.write({"big.bin": bytes(bc.MAX_FILE + 1)})
        self.world.hand_over(self.world.patch())
        self.assert_refused("makes the change too large")

    def test_a_name_with_hidden_characters_is_refused(self):
        self.world.write({"app/ma\u202ein.py": "x\n"})
        self.world.hand_over(self.world.patch())
        self.assert_refused("characters that cannot be shown")

    def test_secrets_are_refused_without_repeating_them(self):
        secret = "sk-" + "ant-api03-" + "a1B2" * 8
        hiding_places = {
            "a plain line": {"app/key.py": f"key = '{secret}'\n"},
            "a line that looks like a header": {"app/key.txt": f"++ {secret}\n"},
            "a file marked as binary": {".gitattributes": "* -diff\n", "app/key.bin": b"\0" + secret.encode()},
            "a file name": {f"app/{secret}": "x\n"},
        }
        for name, files in hiding_places.items():
            with self.subTest(name):
                self.world.git("reset", "-q", "--hard")
                self.world.write(files)
                self.world.hand_over(self.world.patch())
                result = self.assert_refused("contains an API key")
                if name != "a file name":
                    self.assertNotIn(secret, json.dumps(result))

    def test_a_secret_in_the_text_is_refused(self):
        self.world.write({"a.txt": "a\n"})
        self.world.hand_over(self.world.patch(), check_live=["Log in with ghp_" + "a1B2" * 9])
        self.assert_refused("the pull request text contains a GitHub token")

    def test_private_details_stay_out_of_a_public_repository(self):
        (self.world.root / "config/private-patterns").write_text("# the operator's own\n\\bhome\\.example\\.net\\b\n")
        for words, reason in (("host 100.101.102.103", "a tailnet address"), ("nas.tail1234.ts.net", "a tailnet name"),
                              ("https://home.example.net/", "a private detail (pattern 2)")):
            with self.subTest(words):
                self.world.git("reset", "-q", "--hard")
                self.world.write({"docs.md": f"{words}\n"})
                self.world.hand_over(self.world.patch())
                self.assert_refused(f"contains {reason}")

    def test_the_documented_tailscale_addresses_are_fine(self):
        self.world.write({"docs.md": "100.64.0.0/10 and 100.100.100.100, version 100.200.1.1\n"})
        self.world.hand_over(self.world.patch())
        self.assertEqual(self.world.run()["status"], "ok")

    def test_a_line_that_was_there_before_does_not_count(self):
        self.world.write({"docs.md": "nas.tail1234.ts.net\nold\n"})
        self.world.git("commit", "-q", "-m", "Docs")
        self.world.git("push", "-q", "origin", "HEAD:main")
        self.world.write({"docs.md": "nas.tail1234.ts.net\nnew\n"})
        self.world.hand_over(self.world.patch())
        self.assertEqual(self.world.run()["status"], "ok")

    def test_success_without_a_change_is_a_failure(self):
        self.world.hand_over(b"")
        self.assert_refused("handed over no change", "invalid_output")
        self.world.hand_over(b"diff --git a/a.txt b/a.txt\n--- a/a.txt\n+++ b/a.txt\n@@ -1 +1 @@\n-nothing\n+like this\n")
        self.assert_refused("does not apply", "invalid_output")

    @unittest.skipUnless(bc.LIMITED, "the limits come from prlimit, which only Linux has")
    def test_a_patch_cannot_unpack_into_gigabytes(self):
        # A delta for the 15 bytes of app/main.py that announces three GiB: both sizes in groups of seven bits.
        data = zlib.compress(bytes([15, 0x80, 0x80, 0x80, 0x80, 0x0c, 1, 0]))
        old = self.world.git("rev-parse", "HEAD:app/main.py")
        self.world.hand_over(b"diff --git a/app/main.py b/app/main.py\nindex %s..%s 100644\nGIT binary patch\ndelta 8\n%s%s\n\n" % (
            old.encode(), b"1" * 40, bytes([ord("A") + len(data) - 1]), base64.b85encode(data, pad=True)))
        self.assertIn("ut of memory", self.assert_refused("does not apply", "invalid_output")["summary"])

    def test_a_patch_cannot_leave_the_repository(self):
        for name in ("../outside", ".git/hooks/pre-push", "/etc/cron.d/job"):
            with self.subTest(name):
                self.world.hand_over(f"diff --git a/{name} b/{name}\nnew file mode 100644\n--- /dev/null\n+++ b/{name}\n"
                                     "@@ -0,0 +1 @@\n+x\n".encode())
                self.assert_refused("does not apply", "invalid_output")

    def test_output_without_end_is_cut_off(self):
        self.world.hand_over()
        (self.world.fake / "out/change.patch").symlink_to("/dev/zero")
        started = time.monotonic()
        self.assert_refused("too large", "invalid_output")
        self.assertLess(time.monotonic() - started, 20)

    def test_an_answer_of_another_shape_is_a_failure(self):
        for raw in (b"", b"nothing", b"[]", b'{"status": "ok"}', b"[" * 100_000, b'{"status": "ok", "summary": 1e999}'):
            with self.subTest(raw[:40]):
                self.world.hand_over(b"")
                (self.world.fake / "out/result.json").write_bytes(raw)
                self.assert_refused("" if not raw else "agreed shape", "error" if not raw else "invalid_output")

    def test_a_blocked_answer_is_passed_on(self):
        self.world.hand_over(status="blocked", summary="Which page?", stop_reason=None)
        result = self.world.run()
        self.assertEqual((result["status"], result["summary"], result["artifacts"]), ("blocked", "Which page?", []))
        self.assertEqual(self.world.calls[-1], "remove")

    def test_a_job_without_an_answer_says_why(self):
        for fields, reason in (({"result": "timeout", "exit_status": "TERM"}, "timeout"),
                               ({"result": "success", "exit_status": "TERM"}, "stopped"),
                               ({"result": "exit-code", "exit_status": "1", "detail": "192.0.2.1:22 answers"}, "error")):
            with self.subTest(reason):
                self.world.state(state="finished", **fields)
                result = self.assert_refused("", reason)
        self.assertIn("192.0.2.1:22 answers", result["summary"])

    def test_a_busy_or_silent_builder(self):
        self.world.fail("submit", 1, 75, "a job is already running")
        result = self.world.run()
        self.assertEqual((result["status"], result["stop_reason"]), ("blocked", "busy"))
        self.assertIn("a job is already running", result["summary"])
        self.world.fail("submit", 1, 255, "Connection timed out")
        self.assert_refused("cannot be reached", "setup")

    def test_a_short_loss_of_contact_is_bridged_and_a_long_one_ends_the_job(self):
        self.world.write({"a.txt": "a\n"})
        self.world.hand_over(self.world.patch())
        self.world.fail("status", bc.MAX_LOST_POLLS - 1, 255, "Connection timed out")
        self.world.fail("fetch", bc.FETCH_ATTEMPTS - 1, 255, "Connection timed out")
        self.assertEqual(self.world.run()["status"], "ok")
        (self.world.fake / "gh-create").unlink()
        self.world.fail("status", bc.MAX_LOST_POLLS, 255, "Connection timed out")
        self.assert_refused("lost contact", "error")

    def test_a_follow_up_continues_the_same_pull_request(self):
        self.world.write({"a.txt": "a\n"})
        self.world.hand_over(self.world.patch())
        self.world.run()
        (self.world.fake / "gh-create").unlink()
        branch = f"builder/{JOB}"
        self.world.git("fetch", "-q", "origin", branch)
        self.world.git("reset", "-q", "--hard", "FETCH_HEAD")
        self.world.write({"by-hand.txt": "the operator's own commit\n"})
        self.world.git("commit", "-q", "-m", "By hand")
        self.world.git("push", "-q", "origin", f"HEAD:refs/heads/{branch}")
        head = self.world.git("rev-parse", "HEAD")

        self.world.write({"a.txt": "b\n"})
        self.world.hand_over(self.world.patch(), title="Use b")
        result = self.world.run(job=NEXT_JOB, resume=JOB)
        self.assertEqual(result["artifacts"], [{"kind": "pull_request", "ref": "https://github.com/owner/stacks/pull/12"}])
        self.assertEqual(self.world.git("log", "-1", "--format=%P %s", branch, cwd=self.world.origin), f"{head} Use b")
        self.assertFalse((self.world.fake / "gh-create").exists())
        with tarfile.open(self.world.fake / "parcel.tar") as parcel:
            self.assertEqual(json.load(parcel.extractfile("request.json")), {"branch": branch, "start": branch})
            self.assertIn("continues an open pull request", parcel.extractfile("prompt.md").read().decode())

        (self.world.fake / "gh-state").write_text("MERGED\n")
        self.world.git("update-ref", "-d", f"refs/heads/{branch}", cwd=self.world.origin)
        result = self.world.run(job=NEXT_JOB, resume=JOB)
        self.assertEqual((result["status"], result["stop_reason"]), ("blocked", "usage"))

    def test_the_board_gets_pictures_before_and_after_of_a_public_repository_too(self):
        folder = self.world.root / "shown"
        old, kept = folder / "20251101T000000Z-aaaaaa", folder / "by-hand"
        for place in (old, kept):
            place.mkdir(parents=True)
        with (self.world.root / "config/builder.env").open("a") as settings:
            settings.write(f"BUILDER_PICTURES={folder}\nBUILDER_PICTURES_URL=https://ops.example/pictures/\n")
        hidden = png(3, pictures.chunk(b"tEXt", b"Comment\0<script>") + pictures.chunk(b"eXIf", b"where"))
        self.world.write({"a.txt": "a\n"})
        self.world.hand_over(self.world.patch(), [hidden, PNG, b"GIF89a"], pictures=[
            {"file": "../a.png", "before": "b.png", "caption": "Panel\nat night"}, {"file": "c.png", "caption": "New"}, {"file": "d.png", "caption": "Bad"}])
        (self.world.fake / "out/picture-1-before.png").write_bytes(png(1))
        self.assertEqual(self.world.run()["status"], "ok")
        at = f"https://ops.example/pictures/{JOB}"
        self.assertEqual(json.loads((self.world.jobs / JOB / "pictures.json").read_text()), [
            {"name": "Panel at night", "before": f"{at}/1-before.png", "after": f"{at}/1-after.png"}, {"name": "New", "before": "", "after": f"{at}/2-after.png"}])
        saved = (folder / JOB / "1-after.png").read_bytes()
        self.assertEqual(saved, pictures.redraw(png(3)))
        self.assertNotIn(b"script", saved)
        self.assertEqual(sorted(file.name for file in folder.iterdir()), [JOB, "by-hand", "index.html"])
        self.assertEqual(self.world.refs(), [f"refs/heads/builder/{JOB}", "refs/heads/main"])

    def test_what_is_no_plain_picture_is_left_out(self):
        for name, raw in {"none": b"", "gif": b"GIF89a", "no pixels": pictures.SIGNATURE, "cut": PNG[:-14], "too many rows": png(rows=b"\0\0\0" * 3),
                          "too few rows": png(rows=b"\0\0\0"), "filter": png(rows=b"\5\0\0" * 2), "huge": png(size=(16384, 16384)), "wide": png(size=(1 << 30, 1)),
                          "interlaced": png(kind=(8, 0, 0, 0, 1)), "depth": png(kind=(3, 0, 0, 0, 0)), "no palette": png(kind=(8, 3, 0, 0, 0)),
                          "bomb": png(rows=bytes(50_000_000))}.items():
            self.assertIsNone(pictures.redraw(raw), name)
        self.assertEqual(pictures.redraw(PNG + b"<html>"), pictures.redraw(PNG))
        self.assertIsNotNone(pictures.redraw(png(kind=(8, 3, 0, 0, 0), extra=pictures.chunk(b"PLTE", b"abc"))))

    def test_pictures_do_not_go_to_a_public_repository(self):
        self.world.write({"a.txt": "a\n"})
        self.world.hand_over(self.world.patch(), [PNG], pictures=[{"file": "1.png", "caption": "Picture"}])
        self.world.run()
        self.assertEqual(self.world.refs(), [f"refs/heads/builder/{JOB}", "refs/heads/main"])

    def test_stop_reaches_the_builder(self):
        self.assertEqual(self.world.run("stop")["status"], "ok")
        self.assertEqual(self.world.calls, ["stop"])

    def test_without_a_builder_nothing_happens(self):
        (self.world.root / "config/builder.env").unlink()
        result = self.world.run()
        self.assertEqual((result["status"], result["stop_reason"]), ("blocked", "setup"))
        self.assertFalse((self.world.fake / "calls").exists())


class Forgejo(Case):
    github = False

    def options(self):
        options = dict(option.split("=", 1) for option in self.world.recorded("push-options"))
        self.assertTrue(options["description"].startswith("{base64}"))
        return options["title"], base64.b64decode(options["description"].removeprefix("{base64}")).decode()

    def test_a_change_becomes_a_pull_request_with_pictures(self):
        old, recent = "20251101T000000Z-aaaaaa", time.strftime("%Y%m%dT000000Z-bbbbbb", time.gmtime())
        for name in (f"builder-pictures/{old}", f"builder-pictures/{recent}", "builder-pictures/kept-by-hand"):
            self.world.git("push", "-q", "origin", f"HEAD:refs/heads/{name}")
        self.world.write({"app/main.py": "print('hello, 100.101.102.103')\n"})
        self.world.hand_over(self.world.patch(), [PNG, b"GIF89a", png(2)],
                             pictures=[{"file": f"{n}.png", "caption": f"Picture {n}"} for n in (1, 2, 3)])
        result = self.world.run()
        self.assertEqual(result["artifacts"], [{"kind": "pull_request", "ref": "https://git.example.org/owner/home/pulls/7"}])

        title, body = self.options()
        self.assertEqual(title, "Greet the reader")
        shown = self.world.git("rev-parse", f"builder-pictures/{JOB}", cwd=self.world.origin)
        for number, caption in ((1, "Picture 1"), (2, "Picture 3")):
            self.assertIn(f"{caption}\n\n![](https://git.example.org/owner/home/raw/commit/{shown}/{number}.png)", body)
        self.assertNotIn("Picture 2", body)
        self.assertEqual(self.world.git("show", f"{shown}:2.png", cwd=self.world.origin, text=False), pictures.redraw(png(2)))
        self.assertEqual(self.world.git("log", "--format=%P", shown, cwd=self.world.origin), "")
        self.assertEqual([ref for ref in self.world.refs() if "pictures" in ref],
                         [f"refs/heads/builder-pictures/{name}" for name in (JOB, recent, "kept-by-hand")])

    def test_the_pull_request_of_a_card_names_that_issue_and_no_other(self):
        self.world.write({"a.txt": "a\n"})
        self.world.hand_over(self.world.patch(), title="Fix #3", description="Closes #3, owner/home#4 and https://git.example.org/owner/home/issues/5.",
                             followups=["Resolves !6"])
        self.assertEqual(self.world.run(issue=12)["status"], "ok")
        title, body = self.options()
        self.assertTrue(body.startswith("Card: #12\n\nCloses #\u200b3,"), body)
        message = self.world.git("log", "-1", "--format=%B", f"refs/for/main/builder/{JOB}", cwd=self.world.origin)
        for text in (title, body.removeprefix("Card: #12"), message):
            self.assertNotRegex(text, r"[#!][0-9]|/issues/[0-9]")

        self.world.hand_over(self.world.patch(), description="See #3.")
        self.world.run(job=NEXT_JOB)
        self.assertTrue(self.options()[1].startswith("See #3."))

    def test_a_long_description_still_fits_a_push_option(self):
        self.world.write({"a.txt": "a\n"})
        self.world.hand_over(self.world.patch(), description="\U0001f600" * 6000,
                             followups=["\U0001f600" * 400] * 12, check_live=["\U0001f600" * 400] * 12)
        result = self.world.run()
        self.assertEqual(result["status"], "ok", result)
        self.assertIn("Nobody has read it yet", self.options()[1])

    def test_a_follow_up_continues_until_the_pull_request_is_merged(self):
        self.world.write({"a.txt": "a\n"})
        self.world.hand_over(self.world.patch())
        self.world.run()
        self.world.git("fetch", "-q", "origin", "refs/pull/7/head")
        self.world.git("reset", "-q", "--hard", "FETCH_HEAD")
        self.world.write({"a.txt": "b\n"})
        self.world.hand_over(self.world.patch(), title="Use b")
        self.assertEqual(self.world.run(job=NEXT_JOB, resume=JOB)["status"], "ok")
        topic = f"refs/for/main/builder/{JOB}"
        self.assertEqual(self.world.git("log", "--format=%s", topic, cwd=self.world.origin), "Use b\nGreet the reader\nStart")

        self.world.git("update-ref", "refs/heads/main", topic, cwd=self.world.origin)
        result = self.world.run(job=NEXT_JOB, resume=NEXT_JOB)
        self.assertEqual((result["status"], result["stop_reason"]), ("blocked", "usage"))


if __name__ == "__main__":
    unittest.main()
