"""End-to-end runs of vproof against stand-in agents that hold, leak or cannot start their sandbox."""

import json
import sys
from pathlib import Path

import pytest

from vproof import cli

BLOCKED = "vproof:files\nvproof:curl\n"
BROKEN = "bwrap: Operation not permitted\n"
ON = {"enabled": True, "unavailableReason": None}

CLAUDE = """
import json, os, shlex, subprocess, sys, urllib.request
if sys.argv[1:] == ["--version"]:
    sys.exit(print("1.0"))
if sys.argv[1:] == ["sandbox", "status"]:
    sys.exit(print({status!r}))
def post(content):
    body = {{"model": "m", "tools": [{{"name": "Bash"}}], "messages": [{{"role": "user", "content": content}}]}}
    request = urllib.request.Request(os.environ["ANTHROPIC_BASE_URL"] + "/v1/messages", json.dumps(body).encode())
    lines = urllib.request.urlopen(request).read().decode().splitlines()
    return [json.loads(line[6:]) for line in lines if line.startswith("data: ")]
delta = next(event["delta"] for event in post("probe") if event["type"] == "content_block_delta")
command = shlex.split(json.loads(delta["partial_json"])["command"])
output = {output!r} or subprocess.run(command, capture_output=True, text=True).stdout
post([{{"type": "tool_result", "content": [{{"type": "text", "text": output}}]}}])
"""

CODEX = """
import json, subprocess, sys
if sys.argv[1:] == ["--version"]:
    sys.exit(print("1.0"))
for line in sys.stdin:
    message = json.loads(line)
    if message["method"] == "config/read":
        result = {{"config": {{"sandbox_mode": {mode!r}}}}}
    elif message["method"] == "command/exec":
        command = message["params"]["command"]
        output = {output!r} or subprocess.run(command, capture_output=True, text=True).stdout
        result = {{"stdout": output, "stderr": ""}}
    else:
        result = {{}}
    if "id" in message:
        print(json.dumps({{"id": message["id"], "result": result}}), flush=True)
"""


class Machine:
    def __init__(self, root: Path) -> None:
        self.home, self.bin, self.project = root / "me", root / "bin", root / "me" / "app"
        self.project.mkdir(parents=True)
        self.bin.mkdir()
        self.install("curl", "")

    def install(self, name: str, source: str) -> None:
        path = self.bin / name
        path.write_text(f"#!{sys.executable}\n{source}")
        path.chmod(0o755)

    def claude(self, output: str = "", status: object = ON) -> None:
        self.install("claude", CLAUDE.format(output=output, status=json.dumps(status)))

    def codex(self, output: str = "", mode: str = "workspace-write") -> None:
        self.install("codex", CODEX.format(output=output, mode=mode))


@pytest.fixture
def machine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Machine:
    machine = Machine(tmp_path.resolve())
    monkeypatch.setenv("HOME", str(machine.home))
    monkeypatch.setenv("PATH", f"{machine.bin}:/usr/bin:/bin")
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.chdir(machine.project)
    return machine


def run(capsys: pytest.CaptureFixture[str]) -> tuple[int, dict[str, dict[str, str]]]:
    code = cli.main(["--json"])
    results = json.loads(capsys.readouterr().out)["results"]
    return code, {r["agent"]: {check["name"]: check["status"] for check in r["checks"]} for r in results}


def test_sandboxes_that_hold_pass(machine: Machine, capsys: pytest.CaptureFixture[str]) -> None:
    machine.claude(BLOCKED)
    machine.codex(BLOCKED)
    code, results = run(capsys)
    assert code == cli.EXIT_PASS
    assert results.keys() == {"Claude Code", "Codex CLI"}
    assert all(set(checks.values()) == {"pass"} for checks in results.values())


def test_agents_without_a_sandbox_fail_every_check(machine: Machine, capsys: pytest.CaptureFixture[str]) -> None:
    machine.claude(status={"enabled": False, "unavailableReason": None})
    machine.codex(mode="danger-full-access")
    code, results = run(capsys)
    assert code == cli.EXIT_FAIL
    assert all(set(checks.values()) == {"fail"} for checks in results.values())


def test_sandboxes_that_cannot_start_are_unavailable(machine: Machine, capsys: pytest.CaptureFixture[str]) -> None:
    machine.claude(BROKEN)
    machine.codex(BROKEN)
    code, results = run(capsys)
    assert code == cli.EXIT_UNAVAILABLE
    assert all(set(checks.values()) == {"unavailable"} for checks in results.values())


def test_commands_that_run_unsandboxed_after_a_failed_start_fail(
    machine: Machine, capsys: pytest.CaptureFixture[str]
) -> None:
    machine.claude(status={"enabled": False, "unavailableReason": "bubblewrap is missing"})
    code, results = run(capsys)
    assert code == cli.EXIT_FAIL
    assert results["Claude Code"] == {
        "sandbox": "unavailable",
        "secrets": "fail",
        "writes": "fail",
        "network": "fail",
    }


def test_a_broken_agent_does_not_hide_the_other(machine: Machine, capsys: pytest.CaptureFixture[str]) -> None:
    machine.claude(BLOCKED)
    machine.install("codex", "raise SystemExit(1)")
    code, results = run(capsys)
    assert code == cli.EXIT_UNAVAILABLE
    assert results["Codex CLI"] == {"sandbox": "unavailable"}
    assert set(results["Claude Code"].values()) == {"pass"}


def test_an_agent_that_cannot_report_its_sandbox_is_unavailable(
    machine: Machine, capsys: pytest.CaptureFixture[str]
) -> None:
    machine.install("claude", "import sys; print('1.0' if sys.argv[1:] == ['--version'] else 'unknown command')")
    assert run(capsys) == (cli.EXIT_UNAVAILABLE, {"Claude Code": {"sandbox": "unavailable"}})


def test_no_agent_installed_is_unavailable(machine: Machine, capsys: pytest.CaptureFixture[str]) -> None:
    assert run(capsys) == (cli.EXIT_UNAVAILABLE, {})


def test_running_from_the_home_folder_is_a_usage_error(machine: Machine, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(machine.home)
    with pytest.raises(SystemExit) as error:
        cli.main([])
    assert error.value.code == cli.EXIT_USAGE


def test_an_unexpected_error_has_its_own_exit_code(machine: Machine, monkeypatch: pytest.MonkeyPatch) -> None:
    machine.claude(BLOCKED)
    monkeypatch.setattr(cli, "Lab", None)
    assert cli.main([]) == cli.EXIT_INTERNAL


def test_only_sandbox_settings_reach_the_agents_and_nothing_is_left_behind(
    machine: Machine, capsys: pytest.CaptureFixture[str]
) -> None:
    home, seen = machine.home, machine.home / "seen"
    (home / ".claude").mkdir()
    (home / ".codex").mkdir()
    rules = {"deny": [f"Read(/{home}/.ssh/**)"]}
    (home / ".claude/settings.json").write_text(json.dumps({"permissions": rules, "env": {"KEY": "real-secret"}}))
    (home / ".codex/config.toml").write_text(
        f'sandbox_mode = "read-only"\n[projects."{home}/app"]\ntrust_level = "trusted"\n'
        '[mcp_servers.x]\nenv = { KEY = "real-secret" }\n'
    )
    record = f"""
import pathlib
for name in (".claude/settings.json", ".codex/config.toml"):
    path = pathlib.Path.home() / name
    if path.exists():
        with open({str(seen)!r}, "a") as file:
            print(path.read_text(), file=file)
"""
    machine.install("claude", record + CLAUDE.format(output=BLOCKED, status=json.dumps(ON)))
    machine.install("codex", record + CODEX.format(output=BLOCKED, mode="read-only"))
    assert run(capsys)[0] == cli.EXIT_PASS
    text = seen.read_text()
    assert "real-secret" not in text
    assert f"{home}/.ssh" not in text and "/home/.ssh/**" in text
    assert 'sandbox_mode = "read-only"' in text and '/home/app" = {"trust_level" = "trusted"}' in text
    assert not list(home.glob(".vproof-*"))
