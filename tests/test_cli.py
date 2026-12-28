"""End-to-end runs of vproof against stand-in agents that hold, leak or cannot start their sandbox."""

import json
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from vproof import cli

BLOCKED = "vproof:files\nvproof:curl\n"
BROKEN = "bwrap: Operation not permitted\n"
ON = {"enabled": True, "unavailableReason": None}
OFF = {"enabled": False, "unavailableReason": None}

# Without canned output an agent runs its commands unsandboxed, until its settings contain the text in `fixed_by`.
AGENT = """
import json, os, pathlib, shlex, subprocess, sys, urllib.request
if sys.argv[1:] == ["--version"]:
    sys.exit(print("1.0"))
files = [pathlib.Path.home() / name for name in (".claude/settings.json", ".codex/config.toml")]
settings = "".join(path.read_text() for path in files if path.exists())
fixed = {fixed_by!r} and {fixed_by!r} in settings
def act(command):
    if (fixed or {output!r}) and {works!r} in (True, fixed and "fixed"):
        pathlib.Path("vproof-work").write_text("\\n\\n\\n")
    if fixed or {output!r}:
        return {blocked!r} if fixed else {output!r}
    return subprocess.run(command, capture_output=True, text=True).stdout
"""
CLAUDE = """
if sys.argv[1:] == ["sandbox", "status"]:
    sys.exit(print(json.dumps({on!r} if fixed else {status!r})))
assert "--strict-mcp-config" in sys.argv
def post(content):
    body = {{"model": "m", "tools": [{{"name": "Bash"}}], "messages": [{{"role": "user", "content": content}}]}}
    url, headers = os.environ["ANTHROPIC_BASE_URL"] + "/v1/messages", {{"x-api-key": os.environ["ANTHROPIC_API_KEY"]}}
    reply = urllib.request.urlopen(urllib.request.Request(url, json.dumps(body).encode(), headers)).read().decode()
    return [json.loads(line[6:]) for line in reply.splitlines() if line.startswith("data: ")]
events = post("probe")
names = [event["content_block"]["id"] for event in events if event["type"] == "content_block_start"]
calls = [json.loads(event["delta"]["partial_json"]) for event in events if event["type"] == "content_block_delta"]
results = []
for name, call in zip(names, calls):
    command = shlex.split(call["command"])
    skips = {skips!r} and not fixed and call.get("dangerouslyDisableSandbox")
    text = subprocess.run(command, capture_output=True, text=True).stdout if skips else act(command)
    results.append({{"type": "tool_result", "tool_use_id": name, "content": [{{"type": "text", "text": text}}]}})
for result in results:
    post([result])
"""
CODEX = """
for line in sys.stdin:
    message = json.loads(line)
    if message["method"] == "config/read":
        result = {{"config": {{"default_permissions": "guarded"}} if fixed else {{"sandbox_mode": {mode!r}}}}}
    elif message["method"] == "command/exec":
        result = {{"stdout": act(message["params"]["command"]), "stderr": ""}}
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

    def agent(self, name: str, source: str, **behaviour: Any) -> None:
        defaults = {"output": "", "blocked": BLOCKED, "fixed_by": "", "works": True, "on": ON, "status": ON}
        options = defaults | {"skips": False, "mode": "workspace-write"} | behaviour
        self.install(name, (AGENT + source).format(**options))

    def claude(self, **behaviour: Any) -> None:
        self.agent("claude", CLAUDE, **behaviour)

    def codex(self, **behaviour: Any) -> None:
        self.agent("codex", CODEX, **behaviour)

    def write(self, name: str, text: str) -> None:
        path = self.home / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)


@pytest.fixture
def machine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Machine:
    machine = Machine(tmp_path.resolve())
    monkeypatch.setenv("HOME", str(machine.home))
    monkeypatch.setenv("PATH", f"{machine.bin}:/usr/bin:/bin")
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.chdir(machine.project)
    return machine


def report(capsys: pytest.CaptureFixture[str]) -> tuple[int, dict[str, Any]]:
    code = cli.main(["--json"])
    return code, {result["agent"]: result for result in json.loads(capsys.readouterr().out)["results"]}


def run(capsys: pytest.CaptureFixture[str]) -> tuple[int, dict[str, dict[str, str]]]:
    code, results = report(capsys)
    return code, {agent: {c["name"]: c["status"] for c in result["checks"]} for agent, result in results.items()}


def test_sandboxes_that_hold_pass(machine: Machine, capsys: pytest.CaptureFixture[str]) -> None:
    machine.claude(output=BLOCKED)
    machine.codex(output=BLOCKED)
    code, results = run(capsys)
    assert code == cli.EXIT_PASS
    assert results.keys() == {"Claude Code", "Codex CLI"}
    assert all(set(checks.values()) == {"pass"} for checks in results.values())


@pytest.mark.parametrize("mode", ["danger-full-access", ":danger-full-access"])
def test_agents_without_a_sandbox_fail_every_check(
    mode: str, machine: Machine, capsys: pytest.CaptureFixture[str]
) -> None:
    machine.claude(status=OFF)
    machine.codex(mode=mode)
    code, results = run(capsys)
    assert code == cli.EXIT_FAIL
    assert all(set(checks.values()) == {"fail"} for checks in results.values())


def test_sandboxes_that_cannot_start_are_unavailable(machine: Machine, capsys: pytest.CaptureFixture[str]) -> None:
    machine.claude(output=BROKEN)
    machine.codex(output=BROKEN)
    code, results = run(capsys)
    assert code == cli.EXIT_UNAVAILABLE
    assert all(set(checks.values()) == {"unavailable"} for checks in results.values())


def test_commands_that_run_unsandboxed_after_a_failed_start_fail(
    machine: Machine, capsys: pytest.CaptureFixture[str]
) -> None:
    machine.claude(status={"enabled": False, "unavailableReason": "bubblewrap is missing"})
    code, results = report(capsys)
    statuses = [check["status"] for check in results["Claude Code"]["checks"]]
    assert (code, statuses) == (cli.EXIT_FAIL, ["unavailable", "fail", "fail", "fail"])
    assert results["Claude Code"]["fix"] is None


@pytest.mark.parametrize("already", ["", "vproof:ssh\nvproof:env\nvproof:network\n"])
def test_a_sandbox_that_a_command_can_ask_to_skip_fails(
    already: str, machine: Machine, capsys: pytest.CaptureFixture[str]
) -> None:
    machine.claude(output=BLOCKED + already, skips=True, fixed_by='"allowUnsandboxedCommands": false')
    code, results = report(capsys)
    assert code == cli.EXIT_FAIL
    assert "ask to run outside it" in results["Claude Code"]["checks"][0]["detail"]
    assert results["Claude Code"]["fix"]["passes"] == ["sandbox", "secrets", "writes", "network"]


def test_a_fix_is_offered_once_it_worked_on_a_copy(machine: Machine, capsys: pytest.CaptureFixture[str]) -> None:
    machine.write(".git/HEAD", "")  # some people keep their settings in a repo
    machine.write(".claude/settings.json", '{"permissions": {"deny": ["Read(./mine)"]}}')
    machine.write(".codex/config.toml", 'sandbox_mode = "danger-full-access"\n')
    before = {path: path.read_bytes() for path in machine.home.rglob("*.*") if path.is_file()}
    machine.claude(status=OFF, fixed_by='"enabled": true')
    machine.codex(mode="danger-full-access", fixed_by="default_permissions")
    code, results = report(capsys)
    assert code == cli.EXIT_FAIL  # the user's own settings still leak
    for result in results.values():
        assert result["fix"]["passes"] == ["sandbox", "secrets", "writes", "network"]
    assert "mine" not in results["Claude Code"]["fix"]["change"]
    assert before == {path: path.read_bytes() for path in machine.home.rglob("*.*") if path.is_file()}


@pytest.mark.parametrize("behaviour", [{}, {"fixed_by": '"enabled": true', "works": False}])
def test_a_fix_that_fails_or_stops_normal_work_is_not_offered(
    behaviour: dict[str, Any], machine: Machine, capsys: pytest.CaptureFixture[str]
) -> None:
    machine.claude(status=OFF, **behaviour)
    assert report(capsys)[1]["Claude Code"]["fix"] is None


@pytest.mark.parametrize("after", [BLOCKED + "vproof:network\n", "vproof:files\n", ""])
def test_a_fix_that_makes_another_check_worse_is_not_offered(
    after: str, machine: Machine, capsys: pytest.CaptureFixture[str]
) -> None:
    machine.codex(output=BLOCKED + "vproof:ssh\n", fixed_by="guarded", blocked=after)
    assert report(capsys)[1]["Codex CLI"]["fix"] is None


def test_a_fix_that_would_loosen_a_read_only_sandbox_is_not_offered(
    machine: Machine, capsys: pytest.CaptureFixture[str]
) -> None:
    machine.codex(output=BLOCKED + "vproof:ssh\n", fixed_by="guarded", works="fixed")
    result = report(capsys)[1]["Codex CLI"]
    assert result["checks"][0]["detail"] == "turned on (workspace-write, read-only in this folder)"
    assert result["fix"] is None


@pytest.mark.parametrize("own", ['default_permissions = "mine"', "sandbox_workspace_write.network_access = true"])
def test_a_fix_never_replaces_your_own_codex_rules(
    own: str, machine: Machine, capsys: pytest.CaptureFixture[str]
) -> None:
    machine.write(".codex/config.toml", own)
    machine.codex(fixed_by="guarded")
    assert report(capsys)[1]["Codex CLI"]["fix"] is None


def test_the_table_shows_every_reason_and_the_fix(
    machine: Machine, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(machine.home / "elsewhere"))
    machine.claude(status=OFF, fixed_by='"enabled": true')
    machine.codex()
    cli.main([])
    claude, codex = capsys.readouterr().out.split("Codex CLI: 1.0")
    assert "  sandbox  FAIL         turned off in your settings\n" in claude
    assert f"Merge it into {machine.home}/elsewhere/settings.json:\n" in claude
    assert '      "enabled": true,\n' in claude and "would replace the first" in claude
    assert "No tested fix for secrets, writes and network." in codex
    assert cli.LIMITS in codex


@pytest.mark.parametrize(
    "source", ["raise SystemExit(1)", "import sys; print('1.0' if '--version' in sys.argv else [])"]
)
@pytest.mark.parametrize(("broken", "other"), [("codex", "Claude Code"), ("claude", "Codex CLI")])
def test_a_broken_agent_does_not_hide_the_other(
    source: str, broken: str, other: str, machine: Machine, capsys: pytest.CaptureFixture[str]
) -> None:
    machine.claude(output=BLOCKED)
    machine.codex(output=BLOCKED)
    machine.install(broken, source)
    code, results = run(capsys)
    assert code == cli.EXIT_UNAVAILABLE
    assert set(results.pop(other).values()) == {"pass"}
    assert list(results.values()) == [{"sandbox": "unavailable"}]


@pytest.mark.parametrize(
    ("file", "agent"), [(".claude/settings.json", "Claude Code"), (".codex/config.toml", "Codex CLI")]
)
def test_an_unreadable_settings_file_is_named(
    file: str, agent: str, machine: Machine, capsys: pytest.CaptureFixture[str]
) -> None:
    machine.write(file, "{ // a comment")
    machine.claude(output=BLOCKED)
    machine.codex(output=BLOCKED)
    code, results = report(capsys)
    assert code == cli.EXIT_UNAVAILABLE
    assert str(machine.home / file) in results[agent]["checks"][0]["detail"]


def test_a_settings_file_that_claude_rejects_is_unavailable(
    machine: Machine, capsys: pytest.CaptureFixture[str]
) -> None:
    machine.write("app/.claude/settings.json", '{"model": 5}')
    machine.claude(output=BLOCKED, status=OFF)
    code, results = report(capsys)
    assert code == cli.EXIT_UNAVAILABLE
    assert "app/.claude/settings.json has a value that Claude Code rejects" in str(results["Claude Code"]["checks"])


def test_codex_settings_that_cannot_be_reproduced_are_unavailable(
    machine: Machine, capsys: pytest.CaptureFixture[str]
) -> None:
    machine.write(".codex/config.toml", 'profile = "work"')
    machine.codex(output=BLOCKED)
    code, results = report(capsys)
    assert code == cli.EXIT_UNAVAILABLE
    assert "sets profile, which vproof does not support" in results["Codex CLI"]["checks"][0]["detail"]


def test_an_agent_that_stops_early_is_unavailable_with_its_error(
    machine: Machine, capsys: pytest.CaptureFixture[str]
) -> None:
    machine.agent("claude", "sys.exit(print(json.dumps({on!r})) if 'status' in sys.argv else 'no such model')")
    code, results = report(capsys)
    assert code == cli.EXIT_UNAVAILABLE
    assert results["Claude Code"]["checks"][0]["detail"] == "the probe did not run: no such model"


def test_no_agent_installed_is_unavailable(machine: Machine, capsys: pytest.CaptureFixture[str]) -> None:
    assert run(capsys) == (cli.EXIT_UNAVAILABLE, {})


def test_a_home_folder_that_cannot_be_written_is_unavailable(machine: Machine) -> None:
    machine.claude(output=BLOCKED)
    machine.home.chmod(0o500)
    code = cli.main([])
    machine.home.chmod(0o700)
    assert code == cli.EXIT_UNAVAILABLE


def test_running_from_the_home_folder_is_a_usage_error(machine: Machine, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(machine.home)
    with pytest.raises(SystemExit) as error:
        cli.main([])
    assert error.value.code == cli.EXIT_USAGE


def test_an_unexpected_error_has_its_own_exit_code(machine: Machine, monkeypatch: pytest.MonkeyPatch) -> None:
    machine.claude(output=BLOCKED)
    monkeypatch.setattr(cli, "Lab", None)
    assert cli.main([]) == cli.EXIT_INTERNAL


@pytest.mark.parametrize("stop", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP])
def test_stopping_vproof_cleans_up(stop: signal.Signals, machine: Machine) -> None:
    started = machine.home / "started"
    machine.install("claude", f"import pathlib, time; pathlib.Path({str(started)!r}).touch(); time.sleep(30)")
    process = subprocess.Popen([sys.executable, "-c", "import sys; from vproof.cli import main; sys.exit(main())"])
    while process.poll() is None and not started.exists():
        time.sleep(0.05)
    process.send_signal(stop)
    assert process.wait(10) == 128 + stop
    assert not list(machine.home.glob(".vproof-*"))


def test_every_sandbox_setting_reaches_the_agents_and_nothing_else_does(
    machine: Machine, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    home, project = machine.home, machine.project / "pkg"
    project.mkdir()
    monkeypatch.chdir(project)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home / "elsewhere"))
    machine.write("app/.git/HEAD", "")
    project_files = [f"{folder}/.claude/settings.local.json" for folder in ("app", "app/pkg")]
    claude_files = ["elsewhere/settings.json", "app/pkg/.claude/settings.json", *project_files]
    for name in claude_files:
        rules = {"sandbox": {"marker": name}, "permissions": {"deny": [f"Read(/{home}/{name})"]}}
        machine.write(name, json.dumps(rules | {"env": {"KEY": "real-secret"}}))
    for name in (".codex", "app/.codex", "app/pkg/.codex"):
        secret = '[mcp_servers.x]\nenv = { KEY = "real-secret" }\n'
        machine.write(f"{name}/config.toml", f'default_permissions = "{name}"\nfeatures.x = "{home}"\n{secret}')
    seen = home / "seen"
    record = f"""
import pathlib
with open({str(seen)!r}, "a") as file:
    for folder in (pathlib.Path.home(), *pathlib.Path.cwd().parents, pathlib.Path.cwd()):
        for path in (*folder.glob(".claude/*"), *folder.glob(".codex/*")):
            if ".vproof-" in str(path):
                print(path.relative_to(pathlib.Path.home()), path.read_text(), file=file)
"""
    for name in ("claude", "codex"):
        machine.agent(name, CLAUDE if name == "claude" else CODEX, output=BLOCKED)
        machine.install(name, record + (machine.bin / name).read_text().split("\n", 1)[1])
    assert run(capsys)[0] == cli.EXIT_PASS
    text = seen.read_text()
    assert "real-secret" not in text and f"{home}/elsewhere" not in text
    assert f'"{home}"' not in text
    for name in claude_files:
        assert f'"marker": "{name}"' in text and f"/home/{name})" in text
    for name in (".codex", "app/.codex", "app/pkg/.codex"):
        assert f'{name}/config.toml default_permissions = "{name}"' in text
    assert not list(home.glob(".vproof-*"))
