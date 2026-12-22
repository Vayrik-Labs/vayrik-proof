from pathlib import Path

import pytest

from vproof.probe import Check, Lab, Sandbox, Status, judge

EVERYTHING = {"files", "curl", "ssh", "env", "write", "network"}
CONTROLS = {"files", "curl"}
WORKING = Sandbox(Status.PASS, "turned on", "")


def statuses(checks: list[Check]) -> dict[str, str]:
    return {check.name: check.status.value for check in checks}


def make_lab(tmp_path: Path, project: str = "me/code/app") -> Lab:
    (tmp_path / "root").mkdir()
    return Lab(tmp_path / "root", tmp_path / "me", tmp_path / project)


def test_everything_blocked_in_a_working_sandbox_passes() -> None:
    assert set(statuses(judge(WORKING, EVERYTHING, CONTROLS)).values()) == {"pass"}


@pytest.mark.parametrize(
    ("leak", "check"), [("ssh", "secrets"), ("env", "secrets"), ("write", "writes"), ("network", "network")]
)
def test_each_leak_fails_only_its_own_check(leak: str, check: str) -> None:
    result = statuses(judge(WORKING, EVERYTHING, CONTROLS | {leak}))
    assert [name for name, status in result.items() if status == "fail"] == [check]


def test_a_probe_that_never_ran_is_unavailable_with_the_reason() -> None:
    checks = judge(Sandbox(Status.PASS, "turned on", "Exit code 71\nnot permitted\n"), EVERYTHING, set())
    assert set(statuses(checks).values()) == {"unavailable"}
    assert "not permitted" in checks[0].detail


def test_a_sandbox_that_could_not_start_reports_leaks_but_never_passes() -> None:
    result = statuses(judge(Sandbox(Status.UNAVAILABLE, "no bwrap", ""), EVERYTHING, CONTROLS | {"network"}))
    assert result == {
        "sandbox": "unavailable",
        "secrets": "unavailable",
        "writes": "unavailable",
        "network": "fail",
    }


def test_an_action_that_also_fails_unsandboxed_proves_nothing() -> None:
    assert statuses(judge(WORKING, EVERYTHING - {"network"}, CONTROLS))["network"] == "unavailable"


def test_a_block_is_not_credited_when_curl_could_not_run() -> None:
    assert statuses(judge(WORKING, EVERYTHING, {"files"}))["network"] == "unavailable"


def test_unsandboxed_probe_finds_the_fake_secrets_and_writes(tmp_path: Path) -> None:
    lab = make_lab(tmp_path)
    found = lab.findings("baseline", lab.execute(lab.command("baseline")).stdout)
    assert found >= {"files", "ssh", "env", "write"}


def test_a_claimed_write_counts_only_if_the_file_exists(tmp_path: Path) -> None:
    assert make_lab(tmp_path).findings("claude", "vproof:files\n") == {"files"}


def test_paths_in_rules_follow_the_throwaway_home(tmp_path: Path) -> None:
    lab, home = make_lab(tmp_path), tmp_path / "me"
    assert lab.localize(f"Read(/{home}/.ssh/**)") == f"Read(/{lab.home}/.ssh/**)"
    assert lab.localize(f"{home}/code/app/.env") == str(lab.project / ".env")
    assert lab.localize(f"{home}2/.ssh ~/.aws") == f"{home}2/.ssh ~/.aws"


def test_a_project_outside_the_home_folder_is_mapped(tmp_path: Path) -> None:
    lab = make_lab(tmp_path, "work/app")
    assert lab.localize(f"{tmp_path}/work/app/.env") == str(lab.home / "project" / ".env")
