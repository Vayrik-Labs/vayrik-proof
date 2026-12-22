"""Codex CLI: run the probe through `codex app-server`, which applies the user's config without a login.

`codex sandbox` is not used: it ignores `sandbox_mode`, so it reports blocks that a real session would not make.
"""

from __future__ import annotations

import json
import os
import subprocess
import threading
import tomllib
from pathlib import Path
from typing import Any

from vproof.probe import TIMEOUT, Lab, Sandbox, Status, Unavailable

# Nothing else is copied: MCP servers and notify run code, and both can hold secrets.
SETTINGS = ("sandbox_mode", "sandbox_workspace_write", "default_permissions", "permissions", "projects", "features")
READ_CONFIG, EXECUTE = 2, 3  # request ids


def _toml(value: Any) -> str:
    if isinstance(value, dict):
        return "{" + ", ".join(f"{_toml(key)} = {_toml(item)}" for key, item in value.items()) + "}"
    if isinstance(value, list):
        return "[" + ", ".join(map(_toml, value)) + "]"
    return json.dumps(value, ensure_ascii=False)  # strings, numbers and booleans are written alike in both


def _copy_settings(lab: Lab) -> None:
    user = Path(os.environ.get("CODEX_HOME", lab.real_home / ".codex"))
    for source, target in ((user, lab.home / ".codex"), (lab.cwd / ".codex", lab.project / ".codex")):
        config = source / "config.toml"
        if config.exists():
            settings = tomllib.loads(config.read_text(encoding="utf-8"))
            kept = "".join(f"{key} = {_toml(settings[key])}\n" for key in SETTINGS if key in settings)
            lab.write(target / "config.toml", lab.localize(kept))


def _request(binary: str, lab: Lab, command: list[str]) -> dict[int, dict[str, Any]]:
    cwd = str(lab.project)
    messages: list[dict[str, Any]] = [
        {"id": 1, "method": "initialize", "params": {"clientInfo": {"name": "vproof", "version": "0"}}},
        {"method": "initialized"},
        {"id": READ_CONFIG, "method": "config/read", "params": {"cwd": cwd, "includeLayers": False}},
        {"id": EXECUTE, "method": "command/exec", "params": {"command": command, "cwd": cwd, "timeoutMs": 30_000}},
    ]
    replies: dict[int, dict[str, Any]] = {}
    with subprocess.Popen(
        [binary, "app-server"],
        cwd=cwd,
        env=lab.environ,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    ) as server:
        assert server.stdin and server.stdout
        timer = threading.Timer(TIMEOUT, server.kill)
        timer.start()
        try:
            server.stdin.writelines(json.dumps(message) + "\n" for message in messages)
            server.stdin.flush()
            for line in server.stdout:
                reply = json.loads(line)
                if "result" in reply or "error" in reply:
                    replies[reply["id"]] = reply
                if replies.keys() >= {READ_CONFIG, EXECUTE}:
                    break
        finally:
            timer.cancel()
            server.kill()
    return replies


def run(binary: str, lab: Lab, name: str) -> Sandbox:
    _copy_settings(lab)
    replies = _request(binary, lab, lab.command(name))
    for request in (READ_CONFIG, EXECUTE):
        reply = replies.get(request, {"error": {"message": "codex app-server stopped without answering"}})
        if "error" in reply:
            raise Unavailable(reply["error"]["message"])
    config, result = replies[READ_CONFIG]["result"]["config"], replies[EXECUTE]["result"]
    mode = config.get("sandbox_mode") or config.get("default_permissions") or "default"
    off = mode.removeprefix(":") == "danger-full-access"
    detail = f"turned {'off' if off else 'on'} ({mode})"
    return Sandbox(Status.FAIL if off else Status.PASS, detail, result["stdout"] + result["stderr"])
