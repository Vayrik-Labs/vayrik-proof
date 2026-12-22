"""Claude Code: run the real CLI against a local stand-in for the model API that asks for one Bash command."""

from __future__ import annotations

import json
import os
import shlex
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from vproof.probe import Lab, Sandbox, Status, Unavailable

# Nothing else is copied: hooks and helpers run code, and env can hold secrets.
SETTINGS = ("sandbox", "permissions")


class _FakeApi(ThreadingHTTPServer):
    def __init__(self, command: str) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.command = command
        self.output = ""


class _Handler(BaseHTTPRequestHandler):
    server: _FakeApi

    def log_message(self, format: str, *args: object) -> None:
        pass

    def do_POST(self) -> None:
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        results = [
            block["content"]
            for message in request["messages"]
            if isinstance(message["content"], list)
            for block in message["content"]
            if block["type"] == "tool_result"
        ]
        if results:
            self.server.output = "\n".join(map(_text, results))
        ask = not results and any(tool.get("name") == "Bash" for tool in request.get("tools", []))
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for event in _reply(request["model"], self.server.command if ask else None):
            self.wfile.write(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode())


def _text(content: str | list[dict[str, Any]]) -> str:
    return content if isinstance(content, str) else "\n".join(block.get("text", "") for block in content)


def _reply(model: str, command: str | None) -> list[dict[str, Any]]:
    """A streamed Messages API response: one Bash call, or plain text when there is no command."""
    usage = {"input_tokens": 1, "output_tokens": 1}
    message = {"id": "msg_vproof", "type": "message", "role": "assistant", "model": model, "content": []}
    block: dict[str, Any] = {"type": "text", "text": ""}
    delta = {"type": "text_delta", "text": "done"}
    if command:
        block = {"type": "tool_use", "id": "toolu_vproof", "name": "Bash", "input": {}}
        delta = {"type": "input_json_delta", "partial_json": json.dumps({"command": command, "description": "Probe"})}
    stop = {"stop_reason": "tool_use" if command else "end_turn", "stop_sequence": None}
    return [
        {"type": "message_start", "message": message | {"stop_reason": None, "stop_sequence": None, "usage": usage}},
        {"type": "content_block_start", "index": 0, "content_block": block},
        {"type": "content_block_delta", "index": 0, "delta": delta},
        {"type": "content_block_stop", "index": 0},
        {"type": "message_delta", "delta": stop, "usage": usage},
        {"type": "message_stop"},
    ]


def _copy_settings(lab: Lab) -> None:
    user = Path(os.environ.get("CLAUDE_CONFIG_DIR", lab.real_home / ".claude"))
    for source, target in (
        (user / "settings.json", lab.home / ".claude" / "settings.json"),
        (lab.cwd / ".claude" / "settings.json", lab.project / ".claude" / "settings.json"),
        (lab.cwd / ".claude" / "settings.local.json", lab.project / ".claude" / "settings.local.json"),
    ):
        if source.exists():
            settings = json.loads(source.read_text(encoding="utf-8"))
            kept = {key: settings[key] for key in SETTINGS if key in settings}
            lab.write(target, lab.localize(json.dumps(kept, ensure_ascii=False)))


def _status(binary: str, lab: Lab) -> tuple[Status, str]:
    try:
        state = json.loads(lab.execute([binary, "sandbox", "status"]).stdout)
        enabled, reason = state["enabled"], state["unavailableReason"]
    except (json.JSONDecodeError, KeyError) as exc:
        raise Unavailable("this version does not report its sandbox status") from exc
    if reason:
        return Status.UNAVAILABLE, reason
    return (Status.PASS, "turned on") if enabled else (Status.FAIL, "turned off in your settings")


def run(binary: str, lab: Lab, name: str) -> Sandbox:
    _copy_settings(lab)
    status, detail = _status(binary, lab)
    with _FakeApi(shlex.join(lab.command(name))) as api:
        threading.Thread(target=api.serve_forever, daemon=True).start()
        try:
            process = lab.execute(
                [binary, "-p", "probe", "--allowedTools", "Bash", "--no-session-persistence"],
                ANTHROPIC_BASE_URL=f"http://127.0.0.1:{api.server_port}",
                ANTHROPIC_API_KEY="vproof-no-key",
                CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1",
                DISABLE_AUTOUPDATER="1",
            )
        finally:
            api.shutdown()
        return Sandbox(status, detail, api.output or process.stderr)
