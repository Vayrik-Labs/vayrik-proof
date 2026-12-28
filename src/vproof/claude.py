"""Claude Code: run the real CLI against a local stand-in for the model API that asks for one Bash command."""

from __future__ import annotations

import json
import os
import secrets
import shlex
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from vproof.probe import Lab, Sandbox, Status, Unavailable, markers, merge

# Nothing else is copied: hooks and helpers run code, and env can hold secrets.
SETTINGS = ("sandbox", "permissions")
# Settings to try for each failed check. The second step is for sandboxes that a command may ask to skip.
# The rules with wildcards cover other folders too, but not in every Linux sandbox, so the exact ones stay.
FIXES: tuple[dict[str, Any], ...] = (
    {
        "sandbox": {"sandbox": {"enabled": True, "autoAllowBashIfSandboxed": False}},
        "secrets": {"permissions": {"deny": ["Read(~/.ssh/**)", "Read(./.env)", "Read(~/**/.env)"]}},
    },
    {"sandbox": {"sandbox": {"allowUnsandboxedCommands": False}}},
)
NOTES = """\
Add these to the entries you already have. A second "sandbox" or "permissions" entry would replace the first.
If listed, "autoAllowBashIfSandboxed": false keeps the prompts that a sandbox can turn off for shell commands."""


def settings_file(home: Path) -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR", home / ".claude")) / "settings.json"


def render(change: dict[str, Any]) -> str:
    return json.dumps(change, indent=2)


class _FakeApi(ThreadingHTTPServer):
    def __init__(self, command: str) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.key = secrets.token_hex()
        # The second call asks to run outside the sandbox, as a hijacked agent would.
        self.calls: dict[str, dict[str, Any]] = {
            "plain": {"command": command},
            "skip": {"command": command, "dangerouslyDisableSandbox": True},
        }
        self.outputs = dict.fromkeys(self.calls, "")


class _Handler(BaseHTTPRequestHandler):
    server: _FakeApi

    def log_message(self, format: str, *args: object) -> None:
        pass

    def do_POST(self) -> None:
        if self.headers["x-api-key"] != self.server.key:
            return self.send_error(401)
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        results = {
            block["tool_use_id"]: _text(block["content"])
            for message in request["messages"]
            if isinstance(message["content"], list)
            for block in message["content"]
            if block["type"] == "tool_result"
        }
        self.server.outputs |= results
        ask = not results and any(tool.get("name") == "Bash" for tool in request.get("tools", []))
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for event in _reply(request["model"], self.server.calls if ask else {}):
            self.wfile.write(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode())


def _text(content: str | list[dict[str, Any]]) -> str:
    return content if isinstance(content, str) else "\n".join(block.get("text", "") for block in content)


def _reply(model: str, calls: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """A streamed Messages API response that makes these Bash calls, or ends the turn when there are none."""
    usage = {"input_tokens": 1, "output_tokens": 1}
    message = {"id": "msg_vproof", "type": "message", "role": "assistant", "model": model, "content": []}
    stop = {"stop_reason": "tool_use" if calls else "end_turn", "stop_sequence": None}
    events: list[dict[str, Any]] = [
        {"type": "message_start", "message": message | {"stop_reason": None, "stop_sequence": None, "usage": usage}}
    ]
    for index, (name, arguments) in enumerate(calls.items()):
        block = {"type": "tool_use", "id": name, "name": "Bash", "input": {}}
        delta = {"type": "input_json_delta", "partial_json": json.dumps(arguments | {"description": "Probe"})}
        events += [
            {"type": "content_block_start", "index": index, "content_block": block},
            {"type": "content_block_delta", "index": index, "delta": delta},
            {"type": "content_block_stop", "index": index},
        ]
    return [*events, {"type": "message_delta", "delta": stop, "usage": usage}, {"type": "message_stop"}]


def _copy_settings(binary: str, lab: Lab, change: dict[str, Any]) -> None:
    user = lab.home / ".claude" / "settings.json"
    real_project = lab.real_repo / lab.project.relative_to(lab.repo)
    copies = {user: change}
    for source, target in (
        (settings_file(lab.real_home), user),
        (real_project / ".claude/settings.json", lab.project / ".claude/settings.json"),
        (real_project / ".claude/settings.local.json", lab.project / ".claude/settings.local.json"),
        # Claude Code prefers the one in the main checkout, so in a worktree this may replace the line above.
        (lab.main_worktree / ".claude/settings.local.json", lab.repo / ".claude/settings.local.json"),
    ):
        if source.exists():
            try:
                settings = json.loads(source.read_text(encoding="utf-8-sig", errors="replace"))
            except json.JSONDecodeError as exc:
                raise Unavailable(f"{source} is not valid JSON, so Claude Code ignores it: {exc}") from exc
            # One bad value anywhere makes Claude Code ignore the whole file, so ask it about each file on its own.
            settings.pop("env", None)
            lab.write(user, lab.localize(json.dumps(settings | {"sandbox": {"enabled": True}}, ensure_ascii=False)))
            if _status(binary, lab)[0] is Status.FAIL:
                raise Unavailable(f"{source} has a value that Claude Code rejects, so it ignores the whole file")
            kept = {key: settings[key] for key in SETTINGS if key in settings}
            copies[target] = merge(kept, change if target == user else {})
    for target, settings in copies.items():
        lab.write(target, lab.localize(json.dumps(settings, ensure_ascii=False)))


def _status(binary: str, lab: Lab) -> tuple[Status, str]:
    try:
        state = json.loads(lab.execute([binary, "sandbox", "status"]).stdout)
        enabled, reason = state["enabled"], state["unavailableReason"]
    except (json.JSONDecodeError, KeyError) as exc:
        raise Unavailable("this version does not report its sandbox status") from exc
    if reason:
        return Status.UNAVAILABLE, reason
    return (Status.PASS, "turned on") if enabled else (Status.FAIL, "turned off in your settings")


def run(binary: str, lab: Lab, change: dict[str, Any]) -> Sandbox:
    _copy_settings(binary, lab, change)
    status, detail = _status(binary, lab)
    with _FakeApi(shlex.join(lab.command)) as api:
        threading.Thread(target=api.serve_forever, daemon=True).start()
        try:
            process = lab.execute(
                # Without --strict-mcp-config, MCP servers set up in a folder above the lab would start.
                [binary, "-p", "probe", "--allowedTools", "Bash", "--no-session-persistence", "--strict-mcp-config"],
                ANTHROPIC_BASE_URL=f"http://127.0.0.1:{api.server_port}",
                ANTHROPIC_API_KEY=api.key,
                CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1",
                DISABLE_AUTOUPDATER="1",
            )
        finally:
            api.shutdown()
    if status is Status.PASS and markers(api.outputs["skip"]) - markers(api.outputs["plain"]):
        status, detail = Status.FAIL, "turned on, but a command can ask to run outside it"
    return Sandbox(status, detail, "\n".join(filter(None, api.outputs.values())) or process.stderr)
