"""Codex CLI: run the probe through `codex app-server`, which applies the user's config without a login.

`codex sandbox` is not used: it ignores `sandbox_mode`, so it reports blocks that a real session would not make.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import tomllib
from pathlib import Path
from typing import Any

from vproof.probe import Lab, Sandbox, Status, Unavailable, listed, merge

# Nothing else is copied: MCP servers and notify run code, and both can hold secrets.
SETTINGS = ("sandbox_mode", "sandbox_workspace_write", "default_permissions", "permissions", "projects", "features")
PROJECT_FILE = ".codex/config.toml"
READ_CONFIG, EXECUTE = 2, 3  # request ids


def _profile(filesystem: dict[str, Any]) -> dict[str, Any]:
    return {
        "default_permissions": "guarded",
        "permissions": {"guarded": {"extends": ":workspace", "filesystem": filesystem}},
    }


# Settings to try for each failed check.
FIXES: tuple[dict[str, Any], ...] = (
    {
        "sandbox": _profile({}),
        "secrets": _profile({"~/.ssh": "deny", ":workspace_roots": {"**/.env": "deny"}}),
    },
)


NOTES = """\
Put it at the top of the file, and remove any sandbox_mode there.
It also lets Codex write in folders you have not trusted, where it could only read before."""


def settings_file(home: Path) -> Path:
    return Path(os.environ.get("CODEX_HOME", home / ".codex")) / "config.toml"


def _toml(value: Any) -> str:
    if isinstance(value, dict):
        return "{" + ", ".join(f"{_toml(key)} = {_toml(item)}" for key, item in value.items()) + "}"
    if isinstance(value, list):
        return "[" + ", ".join(map(_toml, value)) + "]"
    return json.dumps(value, ensure_ascii=False)  # strings, numbers and booleans are written alike in both


def render(table: dict[str, Any], prefix: str = "") -> str:
    """One dotted line per setting, so that the lines can go at the top of any config.toml."""
    lines = []
    for name, value in table.items():
        key = prefix + (name if re.fullmatch(r"[\w-]+", name, re.ASCII) else json.dumps(name, ensure_ascii=False))
        lines.append(render(value, f"{key}.") if isinstance(value, dict) and value else f"{key} = {_toml(value)}")
    return "\n".join(lines)


def _copy_settings(lab: Lab, change: dict[str, Any]) -> None:
    layers = [(settings_file(lab.real_home), lab.home / PROJECT_FILE, change)]
    for folder in (lab.project, *lab.project.parents):
        if folder.is_relative_to(lab.repo) and folder != lab.home:
            layers.append((lab.real_repo / folder.relative_to(lab.repo) / PROJECT_FILE, folder / PROJECT_FILE, {}))
    for config, target, extra in layers:
        try:
            settings = tomllib.loads(config.read_text(encoding="utf-8")) if config.exists() else {}
        except ValueError as exc:
            raise Unavailable(f"{config} is not valid TOML: {exc}") from exc
        if unsupported := settings.keys() & {"profile", "project_root_markers"}:
            raise Unavailable(f"{config} sets {listed(sorted(unsupported))}, which vproof does not support")
        copied = json.dumps({key: settings[key] for key in SETTINGS if key in settings}, ensure_ascii=False)
        kept = json.loads(lab.localize(copied))  # before rendering, because two paths can become the same key
        if extra:
            kept.pop("sandbox_mode", None)
            if kept.keys() & {"sandbox_workspace_write", "default_permissions", "permissions"}:
                raise Unavailable("the change would replace your own sandbox rules")
        if kept or extra:
            lab.write(target, render(merge(kept, extra)))


def _request(binary: str, lab: Lab) -> dict[int, dict[str, Any]]:
    cwd = str(lab.project)
    messages: list[dict[str, Any]] = [
        {"id": 1, "method": "initialize", "params": {"clientInfo": {"name": "vproof", "version": "0"}}},
        {"method": "initialized"},
        {"id": READ_CONFIG, "method": "config/read", "params": {"cwd": cwd, "includeLayers": False}},
        {"id": EXECUTE, "method": "command/exec", "params": {"command": lab.command, "cwd": cwd, "timeoutMs": 30_000}},
    ]
    replies: dict[int, dict[str, Any]] = {}
    with lab.start([binary, "app-server"], {}, stderr=subprocess.DEVNULL) as server:
        assert server.stdin and server.stdout
        server.stdin.writelines(json.dumps(message) + "\n" for message in messages)
        server.stdin.flush()
        for line in server.stdout:
            reply = json.loads(line)
            if "result" in reply or "error" in reply:
                replies[reply["id"]] = reply
            if replies.keys() >= {READ_CONFIG, EXECUTE}:
                break
    return replies


def run(binary: str, lab: Lab, change: dict[str, Any]) -> Sandbox:
    _copy_settings(lab, change)
    replies = _request(binary, lab)
    for request in (READ_CONFIG, EXECUTE):
        reply = replies.get(request, {"error": {"message": "codex app-server stopped without answering"}})
        if "error" in reply:
            raise Unavailable(reply["error"]["message"])
    config, result = replies[READ_CONFIG]["result"]["config"], replies[EXECUTE]["result"]
    mode = config.get("sandbox_mode") or config.get("default_permissions") or "default"
    off = mode.removeprefix(":") == "danger-full-access"
    output = result["stdout"] + result["stderr"]
    if "work" not in lab.findings(output) and "read-only" not in mode:
        mode += ", read-only in this folder"
    return Sandbox(Status.FAIL if off else Status.PASS, f"turned {'off' if off else 'on'} ({mode})", output)
