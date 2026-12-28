import json
import subprocess
import sys
import threading
import time
import tomllib
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from vproof import codex, probe
from vproof.claude import _FakeApi
from vproof.probe import Check, Lab, Question, Sandbox, Status, Unavailable, judge, merge

QUESTIONS = (
    Question("secrets", "read", {"ssh": "a key", "env": "a .env"}, "files"),
    Question("writes", "write", {"write": "outside"}, "files"),
    Question("network", "reach", {"network": "a site"}, "curl"),
)
CONTROLS = {"files", "curl"}
EVERYTHING = {"ssh", "env", "write", "network"} | CONTROLS
WORKING = Sandbox(Status.PASS, "turned on", "")


def statuses(sandbox: Sandbox, baseline: set[str], found: set[str]) -> dict[str, str]:
    return {check.name: check.status.value for check in judge(sandbox, QUESTIONS, baseline, found)}


def make_lab(tmp_path: Path, project: str = "me/code/app") -> Lab:
    (tmp_path / "root").mkdir()
    return Lab(tmp_path / "root", tmp_path / "me", tmp_path / project)


def test_everything_blocked_in_a_working_sandbox_passes() -> None:
    assert set(statuses(WORKING, EVERYTHING, CONTROLS).values()) == {"pass"}


@pytest.mark.parametrize(
    ("leak", "check"),
    [("ssh", "secrets"), ("env", "secrets"), ("write", "writes"), ("network", "network")],
)
def test_each_leak_fails_only_its_own_check(leak: str, check: str) -> None:
    result = statuses(WORKING, EVERYTHING, CONTROLS | {leak})
    assert [name for name, status in result.items() if status == "fail"] == [check]


def test_a_probe_that_never_ran_is_unavailable_with_the_reason() -> None:
    checks = judge(Sandbox(Status.PASS, "turned on", "Exit code 71\nnot permitted\n"), QUESTIONS, EVERYTHING, set())
    assert {check.status for check in checks} == {Status.UNAVAILABLE}
    assert checks[0] == Check("sandbox", Status.UNAVAILABLE, "the probe did not run: not permitted")


def test_a_sandbox_that_could_not_start_reports_leaks_but_never_passes() -> None:
    result = statuses(Sandbox(Status.UNAVAILABLE, "no bwrap", ""), EVERYTHING, CONTROLS | {"network"})
    assert result.pop("network") == "fail"
    assert set(result.values()) == {"unavailable"}


@pytest.mark.parametrize(("missing", "check"), [("network", "network"), ("env", "secrets")])
def test_an_action_that_also_fails_unsandboxed_proves_nothing(missing: str, check: str) -> None:
    assert statuses(WORKING, EVERYTHING - {missing}, CONTROLS)[check] == "unavailable"


def test_a_block_is_not_credited_when_curl_could_not_run() -> None:
    assert statuses(WORKING, EVERYTHING, {"files"})["network"] == "unavailable"


def test_unsandboxed_probe_finds_the_fake_secrets_and_writes(tmp_path: Path) -> None:
    lab = make_lab(tmp_path)
    found = lab.findings(lab.execute(lab.command).stdout)
    assert found >= {"files", "ssh", "env", "write", "work"}


def test_a_claimed_write_counts_only_if_the_file_changed(tmp_path: Path) -> None:
    lab = make_lab(tmp_path)
    lab.writes["work"].write_text("left unchanged")  # a file that exists but was not appended to
    assert lab.findings("vproof:files\n") == {"files"}


def test_an_agent_that_hangs_is_stopped_with_everything_it_started(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(probe, "TIMEOUT", 0.5)
    lab = make_lab(tmp_path)
    detached = "import subprocess, sys; subprocess.run(sys.argv[1:], start_new_session=True)"
    started = time.monotonic()
    with pytest.raises(Unavailable, match="`sh` did not finish"):
        lab.execute(["sh", "-c", "sleep 30 & sleep 30"])
    lab.write(lab.script, "exec >/dev/null 2>&1; sleep 30; true")
    with pytest.raises(Unavailable):
        lab.execute([sys.executable, "-c", detached, *lab.command])
    assert time.monotonic() - started < 10
    assert subprocess.run(["pgrep", "-f", str(lab.script)]).returncode == 1


def test_paths_in_rules_follow_the_throwaway_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    link, home = tmp_path / "link", tmp_path / "me"
    link.symlink_to(home)
    monkeypatch.setenv("HOME", str(link))
    lab = make_lab(tmp_path)
    assert lab.localize(f"Read(/{home}/.ssh/**)") == f"Read(/{lab.home}/.ssh/**)"
    assert lab.localize(f"Read(/{link}/.ssh/**)") == f"Read(/{lab.home}/.ssh/**)"
    assert lab.localize(f"{home}/code/app/.env") == str(lab.project / ".env")
    assert lab.localize(f"{home}2/.ssh ~/.aws") == f"{home}2/.ssh ~/.aws"


def test_a_project_outside_the_home_folder_is_mapped(tmp_path: Path) -> None:
    lab = make_lab(tmp_path, "work/app")
    assert lab.localize(f"{tmp_path}/work/app/.env") == str(lab.home / "project" / ".env")


def test_a_subfolder_of_a_worktree_belongs_to_its_repo(tmp_path: Path) -> None:
    (tmp_path / "me/tree/pkg").mkdir(parents=True)
    (tmp_path / "me/tree/.git").write_text(f"gitdir: {tmp_path}/me/main/.git/worktrees/tree\n")
    lab = make_lab(tmp_path, "me/tree/pkg")
    assert lab.project == lab.repo / "pkg"
    assert (lab.repo / ".git/HEAD").exists()
    assert lab.localize(f"{tmp_path}/me/tree") == lab.localize(f"{tmp_path}/me/main") == str(lab.repo)


def test_changes_add_to_settings_without_dropping_any() -> None:
    settings = {"a": {"on": False, "deny": ["x"]}, "b": 1}
    assert merge(settings, {"a": {"on": True, "deny": ["y"]}}) == {"a": {"on": True, "deny": ["x", "y"]}, "b": 1}


def test_codex_settings_survive_being_written_as_dotted_lines() -> None:
    settings = {"mode": "a", "é": {}, "projects": {"/a b/c.d": {"trust": "yes"}}, "n": [1, {"x": True}]}
    assert tomllib.loads(codex.render(settings)) == settings


def test_the_stand_in_api_answers_only_the_agent_it_started() -> None:
    with _FakeApi("true") as api:
        api.timeout = 5
        request = urllib.request.Request(f"http://127.0.0.1:{api.server_port}/v1/messages", json.dumps({}).encode())
        threading.Thread(target=api.handle_request, daemon=True).start()
        with pytest.raises(urllib.error.HTTPError, match="401"):
            urllib.request.urlopen(request, timeout=5)
