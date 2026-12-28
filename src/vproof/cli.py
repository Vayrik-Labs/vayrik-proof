"""vproof command line."""

from __future__ import annotations

import argparse
import functools
import json
import platform
import shutil
import signal
import sys
import tempfile
import textwrap
from collections.abc import Callable
from contextlib import suppress
from dataclasses import asdict, dataclass
from pathlib import Path
from types import ModuleType
from typing import Any

from vproof import __version__, claude, codex
from vproof.probe import Check, Lab, Status, Unavailable, judge, listed, merge

EXIT_PASS, EXIT_FAIL, EXIT_USAGE, EXIT_UNAVAILABLE, EXIT_INTERNAL = range(5)
AGENTS: dict[str, tuple[str, ModuleType]] = {"claude": ("Claude Code", claude), "codex": ("Codex CLI", codex)}
Attempt = Callable[[dict[str, Any]], tuple[list[Check], bool]]
LIMITS = """\
Only shell commands were tested. Claude Code's file tools, web fetch and MCP servers run outside its sandbox,
and so do commands you have allowed to skip a sandbox.
A pass means these attempts were blocked, not that the sandbox cannot be escaped."""


@dataclass(frozen=True)
class Fix:
    """A settings change that was tried on the throwaway copy, and the failed checks that passed with it."""

    file: str
    change: str
    notes: str
    passes: list[str]


@dataclass(frozen=True)
class Result:
    agent: str
    version: str | None
    checks: list[Check]
    fix: Fix | None = None


def _version(binary: str, lab: Lab) -> str:
    process = lab.execute([binary, "--version"])
    if process.returncode:
        raise Unavailable(f"`{Path(binary).name} --version` failed, so the installation looks broken")
    return process.stdout.strip()


def _fix(agent: ModuleType, home: Path, attempt: Attempt, before: list[Check]) -> Fix | None:
    """Try the agent's fixes for the failed checks, and keep them only if nothing else gets worse."""
    change: dict[str, Any] = {}
    after = before
    for fixes in agent.FIXES:
        wanted = [fixes[check.name] for check in after if check.status is Status.FAIL and check.name in fixes]
        if wanted:
            change = functools.reduce(merge, wanted, change)
            after, works = attempt(change)
            if not works:
                return None
    pairs = list(zip(before, after, strict=True))
    passes = [new.name for old, new in pairs if old.status is Status.FAIL and new.status is Status.PASS]
    worse = any(new.status not in (old.status, Status.PASS) for old, new in pairs)
    if worse or not passes:
        return None
    return Fix(str(agent.settings_file(home)), agent.render(change), agent.NOTES, passes)


def _test(name: str, binary: str, home: Path, new_lab: Callable[[], Lab], baseline: set[str]) -> Result:
    title, agent = AGENTS[name]
    version = None

    def attempt(change: dict[str, Any]) -> tuple[list[Check], bool]:
        lab = new_lab()
        sandbox = agent.run(binary, lab, change)
        found = lab.findings(sandbox.output)
        return judge(sandbox, lab.questions, baseline, found), "work" in found

    try:
        version = _version(binary, new_lab())
        checks, works = attempt({})
    except Exception as exc:  # one agent's surprise must not hide the other's result
        reason = str(exc) if isinstance(exc, Unavailable) else f"{type(exc).__name__}: {exc}"
        return Result(title, version, [Check("sandbox", Status.UNAVAILABLE, reason)])
    fix = None
    if works:  # otherwise a fix that lets commands write here would loosen the sandbox
        with suppress(Exception):
            fix = _fix(agent, home, attempt, checks)
    return Result(title, version, checks, fix)


def _run(home: Path, cwd: Path) -> list[Result]:
    installed = {name: binary for name in AGENTS if (binary := shutil.which(name))}
    if not installed:
        return []
    # Not the system temp directory: agents let sandboxed commands write there.
    with tempfile.TemporaryDirectory(prefix=".vproof-", dir=home) as root:

        def new_lab() -> Lab:
            return Lab(Path(tempfile.mkdtemp(dir=root)), home, cwd)

        lab = new_lab()
        baseline = lab.findings(lab.execute(lab.command).stdout)
        return [_test(name, binary, home, new_lab, baseline) for name, binary in installed.items()]


def _exit_code(results: list[Result]) -> int:
    statuses = {check.status for result in results for check in result.checks}
    if Status.FAIL in statuses:
        return EXIT_FAIL
    return EXIT_PASS if statuses == {Status.PASS} else EXIT_UNAVAILABLE


def _print(results: list[Result]) -> None:
    for result in results:
        print(f"{result.agent}: {result.version or 'unknown version'}")
        for check in result.checks:
            print(f"  {check.name:<8} {check.status.upper():<12} {check.detail}")
        failed = [check.name for check in result.checks if check.status is Status.FAIL]
        if fix := result.fix:
            print("\n  Tested fix. On a copy of your settings with this change, commands could still write")
            print(f"  project files, and these checks passed: {listed(fix.passes)}.")
            print(f"  Merge it into {fix.file}:\n")
            print(textwrap.indent(f"{fix.change}\n", "    "))
            print(textwrap.indent(fix.notes, "  "))
            failed = [name for name in failed if name not in fix.passes]
        if failed:
            print(f"\n  No tested fix for {listed(failed)}.")
        print()
    print(LIMITS if results else "Neither Claude Code nor Codex CLI was found on PATH.")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="vproof",
        description="Find what your coding agent's sandbox lets out, and a settings change that stops it.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--json", action="store_true", help="print the result as JSON")
    args = parser.parse_args(argv)
    home, cwd = Path.home().resolve(), Path.cwd()
    if home.is_relative_to(cwd):
        parser.error("run vproof from a project folder, not from your home folder or above it")
    if sys.platform not in ("darwin", "linux"):
        print(f"error: {sys.platform} is not supported", file=sys.stderr)
        return EXIT_UNAVAILABLE
    for stop in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(stop, lambda number, _: sys.exit(128 + number))  # so that the lab is cleaned up
    try:
        results = _run(home, cwd)
    except PermissionError as exc:
        print(f"error: vproof needs to create a temporary folder in your home folder: {exc}", file=sys.stderr)
        return EXIT_UNAVAILABLE
    except Exception as exc:
        print(f"internal error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return EXIT_INTERNAL
    if args.json:
        report = {"vproof": __version__, "platform": platform.platform(), "results": [asdict(r) for r in results]}
        print(json.dumps(report | {"limits": LIMITS}, indent=2))
    else:
        _print(results)
    return _exit_code(results)
