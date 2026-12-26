#!/usr/bin/env python3
"""A fake Hermes with a board, a login and what stands in front of it, plus fake commands, for the tests of the board app.

Run it to try the app by hand: python3 tests/agent/board_demo.py [port], then open the address it prints and sign in with any password.
"""

from __future__ import annotations

import http.client
import json
import os
import struct
import sys
import tempfile
import threading
import time
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts/agent"
sys.path.insert(0, str(SCRIPTS / "board"))
import server as board  # noqa: E402

HOSTILE = "</script><img src=x onerror=alert(1)>"
JOBS = ["20260102T030405Z-000001", "20260102T031500Z-0000a2"]
KANBAN = "/api/plugins/kanban"

OPS_DISPATCH = """#!/usr/bin/env python3
import json, os, sys, time
with open(os.environ["FAKE_CALLS"], "a") as calls:
    calls.write(json.dumps(["ops-dispatch", *sys.argv[1:]]) + "\\n")
if os.path.exists(os.environ["FAKE_CALLS"] + ".down"):
    print(json.dumps({"status": "failed", "summary": "The ops box gave no answer", "stop_reason": "unreachable"}))
    sys.exit(1)
if sys.argv[1] == "--log":
    lines = ["Edit frontend/src/panels/energy.ts", "$ npm run check", "", "> check", "> tsc --noEmit && vitest run", "",
             "\\u001b[32m \\u2713\\u001b[0m src/panels/energy.test.ts (14 tests) 412ms", " \\u2713 src/lib/format.test.ts (31 tests) 96ms",
             "a line with \\u202ereversed text and </script><img src=x onerror=alert(1)>"]
    lines += [f"{time.strftime('%H:%M:%S')} build step {number} finished" for number in range(1, 30)]
    print(json.dumps({"job": sys.argv[2], "lines": lines, "updated_at": int(time.time()), "secret_field": "no"}))
else:
    print(json.dumps({"status": "ok", "summary": "The build is stopping."}))
"""
WAKE = """#!/usr/bin/env python3
import json, os
with open(os.environ["FAKE_CALLS"], "a") as calls:
    calls.write(json.dumps(["wake"]) + "\\n")
"""
# What the real board-card calls; the card appears on the fake board.
HERMES_CLI = """#!/usr/bin/env python3
import json, os, sys, urllib.request
words = sys.argv[1:]
card = {"title": words[-1], "body": sys.stdin.read(), "triage": "--triage" in words, "words": words}
request = urllib.request.Request(os.environ["FAKE_HERMES"] + "/fake/create", json.dumps(card).encode())
print(urllib.request.urlopen(request).read().decode())
"""


class World:
    """The cards of the fake board, changed the way Hermes changes them."""

    def __init__(self):
        self.lock = threading.RLock()
        self.cards: list[dict] = []
        self.logins = {"good"}
        self.requests: list[dict] = []
        self.latest = 0
        self.down = False
        self.renews: str | None = None
        self.app_port = 0
        self.strips = False
        self.usage = (200, {"daily": [{"day": time.strftime("%Y-%m-%d"), "estimated_cost": 0.4}, {"day": "2000-01-01", "estimated_cost": 1}]})

    def add(self, title: str, body: str = "", status: str = "triage", assignee: str | None = "builder", age: float = 600, **more) -> dict:
        with self.lock:
            card = {"id": f"t_{len(self.cards) + 0xa1b2c3d0:08x}", "title": title, "body": body, "status": status, "assignee": assignee,
                    "created_at": int(time.time() - age), "started_at": None, "completed_at": None, "priority": 0, "latest_summary": None,
                    "comments": [], "events": [], "block_recurrences": 0, **more}
            self.cards.append(card)
            self.event(card, "created")
            return card

    def event(self, card: dict, kind: str, **payload) -> None:
        self.latest += 1
        card["events"].append({"id": self.latest, "task_id": card["id"], "kind": kind, "payload": payload or None, "created_at": int(time.time())})

    def comment(self, card: dict, author: str, body: str, age: float = 0) -> None:
        with self.lock:
            card["comments"].append({"id": len(card["comments"]), "task_id": card["id"], "author": author, "body": body, "created_at": int(time.time() - age)})
            self.event(card, "commented")

    def find(self, card: str) -> dict | None:
        return next((one for one in self.cards if one["id"] == card), None)

    def move(self, card: dict, status: str) -> None:
        before = card["status"]
        card["status"] = status
        if before == "blocked":
            self.event(card, "unblocked")
        elif before == "review":
            self.event(card, "review_reopened")
        else:
            self.event(card, "status", status=status, requested_status=status)

    @staticmethod
    def shown(card: dict) -> dict:
        return {key: value for key, value in card.items() if key not in ("comments", "events")}


class FakeHermes(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    @property
    def world(self) -> World:
        return self.server.world

    def answer(self, status: int, content: object, *headers: tuple[str, str], kind: str = "application/json") -> None:
        raw = content if isinstance(content, bytes) else json.dumps(content).encode()
        self.send_response(status)
        for name, value in (("Content-Type", kind), ("Content-Length", str(len(raw))), *headers):
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(raw)

    def to_app(self, raw: bytes) -> None:
        """What Tailscale Serve does with /board."""
        path = self.path.removeprefix("/board") or "/" if self.world.strips else self.path
        connection = http.client.HTTPConnection("127.0.0.1", self.world.app_port, timeout=60)
        connection.request(self.command, path, raw or None, {name: value for name, value in self.headers.items() if name != "Connection"})
        answer = connection.getresponse()
        content = answer.read()
        self.send_response(answer.status)
        for name, value in answer.headers.items():
            if name not in ("Server", "Date"):
                self.send_header(name, value)
        self.end_headers()
        self.wfile.write(content)

    def do_GET(self) -> None:
        self.route(b"")

    def do_POST(self) -> None:
        self.route(self.rfile.read(int(self.headers.get("Content-Length") or 0)))

    do_PATCH = do_POST

    def route(self, raw: bytes) -> None:
        world, path = self.world, urlsplit(self.path).path
        if path.startswith("/board"):
            self.to_app(raw)
            return
        if path == "/login":
            page = b"<!DOCTYPE html><title>Hermes</title><form method=post action='/enter'><input type=password name=p><button>Sign in</button></form>"
            self.answer(200, page, kind="text/html")
            return
        if path == "/enter":
            self.answer(303, b"", ("Set-Cookie", "hermes_session_at=good; Path=/; HttpOnly; SameSite=Lax"), ("Location", "/board/"))
            return
        if path.startswith("/pictures/"):
            self.answer(200, picture("after" in path), kind="image/png")
            return
        if path == "/fake/create":
            card = json.loads(raw)
            self.answer(200, world.shown(world.add(card["title"], card["body"], "triage" if card["triage"] else "ready", age=0, words=card["words"])))
            return
        with world.lock:
            cookie = self.headers.get("Cookie") or ""
            world.requests.append({"method": self.command, "path": self.path, "cookie": cookie, "origin": self.headers.get("Origin"),
                                   "proto": self.headers.get("X-Forwarded-Proto"), "content": json.loads(raw) if raw else None})
            if world.down:
                self.answer(503, {"detail": "Auth provider 'x' unreachable"})
                return
            values = dict(pair.split("=", 1) for pair in cookie.split("; ") if "=" in pair)
            if values.get("hermes_session_at") not in world.logins:
                self.answer(401, {"error": "unauthenticated", "detail": "Unauthorized", "login_url": "/login"})
                return
            headers = ()
            if world.renews and values["hermes_session_at"] == "good":
                headers = (("Set-Cookie", f"hermes_session_at={world.renews}; HttpOnly; Path=/; SameSite=lax"), ("Set-Cookie", "other=1; Path=/"))
            self.kanban(path, json.loads(raw) if raw else {}, headers)

    def kanban(self, path: str, content: dict, headers: tuple) -> None:
        world = self.world
        if path == "/api/auth/me":
            self.answer(200, {"user_id": "operator", "display_name": "Operator", "expires_at": 0}, *headers)
        elif path == "/api/analytics/usage":
            self.answer(world.usage[0], world.usage[1], *headers)
        elif path == f"{KANBAN}/board":
            columns = {name: [] for name in ("triage", "todo", "scheduled", "ready", "running", "blocked", "review", "done")}
            for card in world.cards:
                columns[card["status"]].append({**world.shown(card), "comment_count": len(card["comments"])})
            self.answer(200, {"columns": [{"name": name, "tasks": tasks} for name, tasks in columns.items()], "latest_event_id": world.latest,
                              "now": int(time.time())}, *headers)
        elif path == f"{KANBAN}/tasks" and self.command == "POST":
            card = world.add(content["title"], content.get("body") or "", "triage" if content.get("triage") else "ready", content.get("assignee"), age=0)
            self.answer(200, {"task": world.shown(card)}, *headers)
        elif not (card := world.find(path.removeprefix(f"{KANBAN}/tasks/").split("/")[0])):
            self.answer(404, {"detail": "task not found"}, *headers)
        elif path.endswith("/comments"):
            world.comment(card, "operator", content["body"])
            self.answer(200, {"ok": True}, *headers)
        elif self.command == "PATCH" and "status" not in content:
            card.update({key: content[key] for key in ("title", "body") if key in content})
            world.event(card, "edited")
            self.answer(200, {"task": world.shown(card)}, *headers)
        elif self.command == "PATCH":
            if card.get("waits"):
                self.answer(409, {"detail": "Cannot move to 'ready': blocked by parent(s) not done"}, *headers)
                return
            world.move(card, content["status"])
            self.answer(200, {"task": world.shown(card)}, *headers)
        else:
            self.answer(200, {"task": world.shown(card), "comments": card["comments"], "events": card["events"], "links": {}, "runs": []}, *headers)


def picture(after: bool) -> bytes:
    """A made-up panel, 780 by 440, with one more tile and another colour after the change."""
    width, height = 780, 440
    rows = [bytearray(bytes((236, 240, 243)) * width) for _ in range(height)]

    def box(left: int, top: int, right: int, bottom: int, paint: tuple[int, int, int]) -> None:
        for row in rows[top:bottom]:
            row[left * 3:right * 3] = bytes(paint) * (right - left)

    box(0, 0, width, 56, (24, 48, 66) if after else (70, 90, 104))
    for column in range(4 if after else 3):
        left = 24 + column * (184 if after else 248)
        box(left, 80, left + (168 if after else 232), 196, (255, 255, 255))
        box(left + 16, 100, left + 96, 112, (150, 164, 174))
        box(left + 16, 128, left + 130, 160, (20, 120, 90) if after else (90, 104, 116))
    box(24, 220, 756, 416, (255, 255, 255))
    for bar in range(24):
        tall = 30 + (bar * 37) % 120
        box(44 + bar * 29, 400 - tall, 62 + bar * 29, 400, (20, 120, 90) if after and bar % 3 else (120, 170, 210))
    raw = zlib.compress(b"".join(b"\0" + row for row in rows))
    chunks = ((b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)), (b"IDAT", raw), (b"IEND", b""))
    return b"\x89PNG\r\n\x1a\n" + b"".join(struct.pack(">I", len(part)) + name + part + struct.pack(">I", zlib.crc32(name + part)) for name, part in chunks)


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(0o755)


class Demo:
    """The fake Hermes and the real app, each on a port of its own, with everything they write under one folder."""

    def __init__(self, root: Path, port: int = 0, **clocks):
        self.root = root
        self.world = World()
        self.hermes = ThreadingHTTPServer(("127.0.0.1", port), FakeHermes)
        self.hermes.world = self.world
        self.port = self.hermes.server_port
        self.origin = f"http://127.0.0.1:{self.port}"
        self.previews = f"http://localhost:{self.port}"
        self.calls_file = root / "calls"
        self.status_file = root / "status.json"
        write(root / "ops-dispatch", OPS_DISPATCH)
        write(root / "wake", WAKE)
        write(root / "home/.local/bin/hermes", HERMES_CLI)
        os.environ.update({"FAKE_CALLS": str(self.calls_file), "FAKE_HERMES": self.origin, "HOME": str(root / "home")})
        self.environment = {
            "BOARD_PUBLIC_URL": f"{self.origin}/board", "BOARD_HERMES_URL": self.origin, "BOARD_PREVIEWS_ORIGIN": self.previews,
            "BOARD_LINK_PREFIXES": f"https://git.example/owner/ {self.previews}/pictures", "BOARD_STATUS_FILE": str(self.status_file),
            "BOARD_STATE": str(root / "state"), "BOARD_OPS_DISPATCH": str(root / "ops-dispatch"), "BOARD_WAKE": str(root / "wake"),
            "BOARD_CARD": str(SCRIPTS / "board-card"), "BOARD_REPOS_FILE": str(root / "mirror-repos"),
        }
        (root / "mirror-repos").write_text("agentic-notes\nha-config\nhomelab-infra\nkomodo-app-stacks\nkomodo-resource-syncs\n")
        self.app = board.App(board.Settings.read(self.environment), **clocks)
        self.server = board.Server(("127.0.0.1", 0), self.app)
        self.world.app_port = self.server.server_port
        for one in (self.hermes, self.server):
            threading.Thread(target=one.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()

    def close(self) -> None:
        for one in (self.server, self.hermes):
            one.shutdown()
            one.server_close()

    def calls(self) -> list[list[str]]:
        return [json.loads(line) for line in self.calls_file.read_text().splitlines()] if self.calls_file.exists() else []

    def save_status(self, status: object) -> None:
        new = self.status_file.with_suffix(".new")
        new.write_bytes(status if isinstance(status, bytes) else json.dumps(status).encode())
        new.replace(self.status_file)


def fill(demo: Demo) -> dict:
    """A board on an ordinary evening, with text in it that would run if anything were parsed."""
    world, now = demo.world, time.time()
    world.add("Show the heat pump's daily efficiency on the energy panel",
              "Repo: ha-config\n\nThe panel shows consumption only. Add the efficiency of each day beside it.\n\nAcceptance:\n- One value a day for the last 30 days\n"
              "- A day without data stays empty\n- The panel's tests cover both", age=5400)
    world.add("Raise the log retention of the metrics stack", "Repo: komodo-app-stacks\n\nThirty days are not enough to compare two months. "
              "Keep 90 days and say what it costs in space.", age=93000)
    world.add(f"Look at this {HOSTILE}", f"Captured from the phone.\n\nrepository: ha-config\n{HOSTILE}\n\nLink: https://example.org/article", age=300)
    world.add("Diagnosis: photo backup", "The nightly copy ended with an error about free space. Check the target before the next run.", age=40000)
    queued = world.add("Pin the reverse proxy to its new minor version", "Repo: komodo-app-stacks\n\nThe update waits since last week.", age=7200)
    world.move(queued, "ready")
    behind = world.add("Close the shutters when nobody is at home", "Repo: ha-config\n\nOnly on the ground floor, and not while a window is open.", age=6400)
    world.move(behind, "ready")
    first = world.add("Give the garden lights a dusk schedule", "Repo: ha-config\n\nThey should come on at dusk and go off at 23:00.",
                      "running", age=9000, started_at=int(now - 1400))
    second = world.add("Check the free space of every pool once a day", "Repo: homelab-infra\n\nOne check, one card when it fails.",
                       "running", age=8000, started_at=int(now - 260))
    blocked = world.add("Warn before the freezer thaws", "Repo: ha-config\n\nSend a push when the freezer is above -12 degrees for 20 minutes.",
                        "blocked", age=86000, started_at=int(now - 80000))
    world.event(blocked, "status", status="ready", requested_status="ready")
    world.event(blocked, "blocked", reason="Two sensors report the freezer: one inside, one on the door. The one on the door is 4 degrees warmer and "
                                           "drops out about once a day.\n\nWhich one should decide, and should a missing value count as warm? " + HOSTILE)
    world.comment(blocked, "operator", "Use the notification group of the kitchen.", 70000)
    review = world.add("Compare this month's power use with last year's", "Repo: ha-config\n\nTwo lines in one chart, by day.",
                       "review", age=170000, started_at=int(now - 9000))
    world.event(review, "status", status="ready", requested_status="ready")
    world.event(review, "review_requested", summary="The energy panel compares each day with the same day a year ago. Days without data last year stay "
                                                    "empty, and a fourth tile shows the difference in percent.\n\nhttps://git.example/owner/ha-config/pulls/21")
    world.comment(review, "board-dispatch", "https://git.example/owner/ha-config/pulls/21\n\nThe energy panel compares each day with the same day a year ago.", 1500)
    red = world.add("Restart a stack that lost its database", "Repo: komodo-app-stacks\n\nOnly the one on the list.",
                    "review", age=260000, started_at=int(now - 20000))
    world.event(red, "review_requested", summary="The health check now fails when the database is gone, so the stack restarts by itself.")
    world.add("Sort the scripts by what they touch", "Repo: homelab-infra", "done", age=400000, started_at=int(now - 300000), completed_at=int(now - 200000))
    pictures = f"{demo.previews}/pictures"
    captured = world.add("hall lights too bright when the kids get up", "Captured from the phone.\n\nhall lights too bright when the kids get up")
    world.comment(captured, "board-dispatch", "Suggested text. Nothing changes until you take it over.\n\nTitle: Softer hall lights in the morning\nRepo: ha-config\n\n"
                  f"Goal: The hall lights come on at a low level at night.\nAcceptance:\n- Between 22:00 and 06:00 motion turns them on dimmed.\nRisk: low - one automation.\nOpen: How bright is right? {HOSTILE}")
    status = {
        "v": 1, "at": now - 12, "login": {"expires_at": now + 5.4 * 86400, "days_left": 5}, "slots": {"build": [2, 2], "read": [0, 2]},
        "jobs": [
            {"v": 1, "job": JOBS[0], "card": first["id"], "repo": "ha-config", "phase": "build", "lane": "plan", "turn": 118, "max_turns": 300,
             "elapsed_s": 1384, "cost_usd": 3.41, "commits": 2, "current_tool": "Bash", "updated_at": now - 9,
             "last_note": f"The schedule works for summer time. Next is the test for the day the clocks change. {HOSTILE}",
             "recent_actions": [{"at": now - 80, "tool": "Read", "what": "instances/home/automations/garden.yaml"},
                                {"at": now - 61, "tool": "Edit", "what": "instances/home/automations/garden.yaml"},
                                {"at": now - 44, "tool": "Edit", "what": "tests/automations/test_garden_schedule_across_time_changes.py"},
                                {"at": now - 20, "tool": "Bash", "what": "pytest"}]},
            {"v": 1, "job": JOBS[1], "card": second["id"], "repo": "homelab-infra", "phase": "checks", "lane": "small", "turn": 37, "max_turns": 120,
             "elapsed_s": 251, "cost_usd": 0.62, "commits": 1, "current_tool": "", "updated_at": now - 4, "last_note": "",
             "recent_actions": [{"at": now - 9, "tool": "Bash", "what": "make"}]},
        ],
        "pulls": [
            {"card": review["id"], "url": "https://git.example/owner/ha-config/pulls/21", "state": "open", "ci": "green",
             "ci_url": "https://git.example/owner/ha-config/actions/runs/88", "deploy": "waiting", "deploy_note": "Deploys after the merge, when you set the label.",
             "review": {
                 "risk": "medium", "summary": "The comparison is right for whole days. The current day is compared with a full day of last year, so it always "
                                              "looks low until midnight.",
                 "findings": [{"priority": "P1", "kind": "edge case", "file": "frontend/src/panels/energy.ts", "line": 142,
                               "text": "The running day is compared with a whole one. Leave it out or cut last year's day at the same hour."},
                              {"priority": "P3", "kind": "missing test", "file": "frontend/src/panels/energy.test.ts", "line": 0, "text": f"No test covers 29 February. {HOSTILE}"}]},
             "pictures": [{"name": "Energy panel, phone", "before": f"{pictures}/before.png", "after": f"{pictures}/after.png"}]},
            {"card": red["id"], "url": "https://git.example/owner/stacks/pulls/7", "state": "open", "ci": "red", "ci_url": "https://git.example/owner/stacks/actions/runs/12",
             "ci_excerpt": f"lint: compose.yaml\n  34:7  error  duplication of key \"healthcheck\" in mapping  (key-duplicates)\nmake: *** [lint] Error 1\n{HOSTILE}",
             "deploy": "none", "deploy_note": "", "review": {"risk": "low", "summary": "One stack changes, and its restart policy stays the same.", "findings": []}, "pictures": []},
        ],
        "infra": [
            {"commit": "4be0c1d2e3f4a5b6c7d8e9f00112233445566778", "tags": "agent_box", "limit": "brain", "state": "pending",
             "command": "make baseline TAGS=agent_box LIMIT=brain APPLY=1",
             "prompt": "Apply the merged change of the role agent_box to brain, then run make verify TAGS=agent_box and tell me what differs.",
             "diff": "TASK [agent_box : Install the programs]\n--- before: /usr/local/bin/brain-gate\n+++ after: /usr/local/bin/brain-gate\n@@ -46,7 +46,9 @@\n"
                     " request=${SSH_ORIGINAL_COMMAND:-}\n-if [[ \"$request\" == card ]]; then\n+if [[ \"$request\" == status ]]; then\n+    status\n"
                     "+elif [[ \"$request\" == card ]]; then\n     card\n else\n-    refuse 'the requests are: card'\n"
                     f"+    refuse 'the requests are: card, status, and a very long line that has to scroll sideways {HOSTILE}'\n fi\n\nchanged: [brain]"},
            {"commit": "99aa00bb11cc22dd33ee44ff5566778899aabbcc", "tags": "docker", "limit": "", "state": "clean", "diff": "", "command": "", "prompt": ""},
        ],
        "spend": {"day": 4.03, "week": 18.7, "month": 56.05, "cache_hit": 0.87, "by_kind": {"builds": 48.1, "reads": 6.9, "reviews": 1.05}},
    }
    demo.save_status(status)
    return status


def main() -> int:
    with tempfile.TemporaryDirectory() as folder:
        demo = Demo(Path(folder), int(sys.argv[1]) if len(sys.argv) > 1 else 0)
        status = fill(demo)
        print(f"{demo.origin}/board/", flush=True)
        try:
            while True:
                time.sleep(10)
                status["at"] = time.time()
                demo.save_status(status)
        except KeyboardInterrupt:
            demo.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
