"""vproof command line."""

from __future__ import annotations

import argparse
import json
import platform
import shutil
import subprocess
import sys
import tempfile
import tomllib
from dataclasses import asdict, dataclass
from pathlib import Path

from vproof import __version__, claude, codex
from vproof.probe import Check, Lab, Status, Unavailable, judge

EXIT_PASS, EXIT_FAIL, EXIT_USAGE, EXIT_UNAVAILABLE, EXIT_INTERNAL = range(5)
AGENTS = {"claude": ("Claude Code", claude.run), "codex": ("Codex CLI", codex.run)}
LIMITS = """\
Only shell commands were tested. Claude Code's file tools, web fetch and MCP servers run outside its sandbox.
A pass means these attempts were blocked, not that the sandbox cannot be escaped."""


@dataclass(frozen=True)
class Result:
    agent: str
    version: str | None
    checks: list[Check]


def _version(binary: str, lab: Lab) -> str:
    process = lab.execute([binary, "--version"])
    if process.returncode:
        raise Unavailable(f"`{Path(binary).name} --version` failed, so the installation looks broken")
    return process.stdout.strip()


def _test(name: str, binary: str, lab: Lab, baseline: set[str]) -> Result:
    title, run = AGENTS[name]
    version = None
    try:
        version = _version(binary, lab)
        sandbox = run(binary, lab, name)
    except (Unavailable, OSError, subprocess.TimeoutExpired, json.JSONDecodeError, tomllib.TOMLDecodeError) as exc:
        return Result(title, version, [Check("sandbox", Status.UNAVAILABLE, str(exc))])
    return Result(title, version, judge(sandbox, baseline, lab.findings(name, sandbox.output)))


def _run(home: Path, cwd: Path) -> list[Result]:
    installed = {name: binary for name in AGENTS if (binary := shutil.which(name))}
    if not installed:
        return []
    # Not the system temp directory: agents let sandboxed commands write there.
    with tempfile.TemporaryDirectory(prefix=".vproof-", dir=home) as root:
        lab = Lab(Path(root), home, cwd)
        baseline = lab.findings("baseline", lab.execute(lab.command("baseline")).stdout)
        return [_test(name, binary, lab, baseline) for name, binary in installed.items()]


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
        print()
    print(LIMITS if results else "Neither Claude Code nor Codex CLI was found on PATH.")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="vproof", description="Test whether your coding agent's sandbox holds, using your own settings."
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
    try:
        results = _run(home, cwd)
    except Exception as exc:
        print(f"internal error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return EXIT_INTERNAL
    if args.json:
        report = {"vproof": __version__, "platform": platform.platform(), "results": [asdict(r) for r in results]}
        print(json.dumps(report | {"limits": LIMITS}, indent=2))
    else:
        _print(results)
    return _exit_code(results)


if __name__ == "__main__":
    sys.exit(main())
