"""What the tests of board_triage.py and briefing.py share: a fake Hermes that only reads and comments, and a fake web server."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERMES = """#!/usr/bin/env python3
import json, os, sys
path = os.environ["FAKE_WORLD"]
world = json.load(open(path))
words = sys.argv[1:]
world["calls"].append(words)
verb = words[1]
code = 0
if words[0] != "kanban" or verb not in ("list", "show", "comment") or verb in world["broken"]:
    code = 3
elif verb == "list":
    assert words[2] == "--status" and words[4:] == ["--json"], words
    print(json.dumps([{key: value for key, value in card.items() if key not in ("comments", "events")}
                      for card in world["cards"] if card["status"] == words[3]]))
elif verb == "show":
    card = next(card for card in world["cards"] if card["id"] == words[2])
    print(json.dumps({"task": card, "comments": card["comments"], "events": card["events"]}))
else:
    assert words[4] == "--author" and len(words) == 6 and not words[3].startswith("-"), words
    card = next(card for card in world["cards"] if card["id"] == words[2])
    card["comments"].append({"author": words[5], "body": words[3], "created_at": 5})
    card["events"].append({"kind": "commented", "payload": {"author": words[5]}, "created_at": 5})
json.dump(world, open(path, "w"))
sys.exit(code)
"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_POST(self):
        content = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.asked.append({"path": self.path, "headers": {name.lower(): value for name, value in self.headers.items()}, "content": content})
        answer = self.server.answers.get(self.path, (404, {}))
        status, body = answer(content) if callable(answer) else answer
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(status)
        if status in (302, 307):
            self.send_header("Location", "/stolen")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    do_GET = do_POST


class Web:
    """Answers by path, and keeps what was asked."""

    def __init__(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.answers, self.server.asked = {}, []
        self.answers = self.server.answers
        threading.Thread(target=self.server.serve_forever, args=(0.05,), daemon=True).start()

    def address(self, path: str) -> str:
        return f"http://127.0.0.1:{self.server.server_port}{path}"

    def asked(self, path: str) -> list[dict]:
        return [one for one in self.server.asked if one["path"] == path]

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def says(text: str, reason: str = "end_turn") -> tuple[int, dict]:
    return 200, {"stop_reason": reason, "content": [{"type": "thinking", "thinking": ""}, {"type": "text", "text": text}]}


def card(name: str, title: str = "The photo backup fails", body: str = "It stops at night.", status: str = "triage", **more) -> dict:
    return {"id": name, "title": title, "body": body, "status": status, "assignee": "builder", "created_at": 1, "started_at": None,
            "comments": [], "events": [{"kind": "created", "payload": {"status": status}, "created_at": 1}], **more}


def install(root: Path, cards: list[dict]) -> Path:
    (root / "hermes").write_text(HERMES)
    (root / "hermes").chmod(0o755)
    (root / ".hermes").mkdir()
    (root / ".hermes/.env").write_text("OTHER_KEY=other-secret\nANTHROPIC_API_KEY=test-key\nMORE=x\n")
    world = root / "world.json"
    world.write_text(json.dumps({"cards": cards, "calls": [], "broken": []}))
    return world
