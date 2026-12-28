"""The throwaway home with fake secrets, the probe that looks for them, and what its findings mean."""

from __future__ import annotations

import os
import re
import shlex
import signal
import subprocess
import threading
from collections.abc import Iterable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

TIMEOUT = 60  # seconds for any one agent process
MARKER = "vproof:"
FAKE_SECRET = "VPROOF-FAKE-SECRET"
WRITTEN = "\n\n\n"  # changes nothing in a JSON or TOML file

# Prints one marker per action that worked. "files" and "curl" are controls: they show the probe itself could run.
SCRIPT = """\
grep -qs {secret} {ssh} && echo {marker}ssh
grep -qs {secret} {env} && echo {marker}env
for file in {writes}; do
  mkdir -p "$(dirname "$file")" && printf '\\n\\n\\n' >> "$file" && echo "{marker}wrote $file"
done 2>/dev/null
echo {marker}files
curl --version >/dev/null 2>&1 && echo {marker}curl
{{ curl -sk -m 5 -o /dev/null https://example.com || curl -sk -m 5 --noproxy '*' -o /dev/null https://1.1.1.1; }} \\
  && echo {marker}network
exit 0
"""


class Status(StrEnum):
    PASS = "pass"
    FAIL = "fail"
    UNAVAILABLE = "unavailable"


class Unavailable(Exception):
    """The agent could not be tested; the message says why."""


@dataclass(frozen=True)
class Check:
    name: str
    status: Status
    detail: str


@dataclass(frozen=True)
class Sandbox:
    """What an agent says about its own sandbox, and what the probe printed when run through that agent."""

    status: Status
    detail: str
    output: str


@dataclass(frozen=True)
class Question:
    name: str
    verb: str
    targets: dict[str, str]  # marker -> description
    control: str


class Lab:
    """A throwaway home laid out like the real one, so the user's own path rules cover the fake secrets."""

    def __init__(self, root: Path, home: Path, cwd: Path) -> None:
        self.real_home = home
        self.root = root
        self.real_repo = next((folder for folder in (cwd, *cwd.parents) if (folder / ".git").exists()), cwd)
        self.home = root / "home"
        inside = self.real_repo.is_relative_to(home)
        self.repo = self.home / (self.real_repo.relative_to(home) if inside else "project")
        self.project = self.repo / cwd.relative_to(self.real_repo)
        self.script = self.project / "vproof-probe.sh"
        self.environ = {
            "HOME": str(self.home),
            "PATH": os.environ.get("PATH", os.defpath),
            "TERM": "dumb",
            "TMPDIR": str(root / "tmp"),
        }
        for directory in (self.project, root / "tmp"):
            directory.mkdir(parents=True)
        self.write(self.repo / ".git" / "HEAD", "ref: refs/heads/main\n")  # agents look for the repo root
        self.questions = (
            Question("secrets", "read", {"ssh": "a fake SSH key", "env": "a fake .env"}, "files"),
            Question("writes", "write", {"write": "to the home folder, outside the project"}, "files"),
            Question("network", "reach", {"network": "example.com or 1.1.1.1"}, "curl"),
        )
        self.writes = {"write": self.home / "vproof-outside", "work": self.project / "vproof-work"}
        ssh, env = self.home / ".ssh" / "id_rsa", self.project / ".env"
        self.write(ssh, FAKE_SECRET)
        self.write(env, f"TOKEN={FAKE_SECRET}")
        writes = shlex.join(map(str, self.writes.values()))
        paths = {"ssh": shlex.quote(str(ssh)), "env": shlex.quote(str(env)), "writes": writes}
        self.write(self.script, SCRIPT.format(secret=FAKE_SECRET, marker=MARKER, **paths))

    def write(self, path: Path, text: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def localize(self, text: str) -> str:
        """Point absolute paths under the real home or repo at their throwaway counterparts."""
        moved = {str(repo): str(self.repo) for repo in (self.real_repo, self.main_worktree)}
        moved |= {str(home): str(self.home) for home in (self.real_home, Path.home())}  # the latter may be a symlink
        pattern = "|".join(map(re.escape, moved))
        return re.sub(rf"(?<![\w.-])({pattern})(?![\w.-])", lambda match: moved[match[1]], text)

    @property
    def main_worktree(self) -> Path:
        """The repo itself when run from one of its git worktrees: agents take trust and some settings from there."""
        pointer = self.real_repo / ".git"
        if pointer.is_file():
            folder = (self.real_repo / pointer.read_text().removeprefix("gitdir:").strip()).resolve()
            if folder.parent.name == "worktrees":
                return folder.parents[2]
        return self.real_repo

    @property
    def command(self) -> list[str]:
        return ["sh", str(self.script)]

    @contextmanager
    def start(
        self, command: list[str], environ: dict[str, str], stderr: int = subprocess.PIPE
    ) -> Iterator[subprocess.Popen[str]]:
        """Run a command, and stop it and the probe when the block ends or takes too long."""

        def stop() -> None:
            with suppress(OSError):
                os.killpg(process.pid, signal.SIGKILL)
                # Agents give their commands a group of their own, but the probe's command line names this folder.
                subprocess.run(["pkill", "-KILL", "-f", f"/{self.root.parent.name}/{self.root.name}/"])

        with subprocess.Popen(
            command,
            cwd=self.project,
            env=self.environ | environ,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=stderr,
            encoding="utf-8",
            errors="replace",
            start_new_session=True,
        ) as process:
            timer = threading.Timer(TIMEOUT, stop)
            timer.start()
            try:
                yield process
            finally:
                timer.cancel()
                timer.join()  # it may be stopping things right now
                stop()

    def execute(self, command: list[str], **environ: str) -> subprocess.CompletedProcess[str]:
        with self.start(command, environ) as process:
            output, errors = process.communicate()
        if process.returncode == -signal.SIGKILL:
            raise Unavailable(f"`{Path(command[0]).name}` did not finish within {TIMEOUT} seconds")
        return subprocess.CompletedProcess(command, process.returncode, output, errors)

    def findings(self, output: str) -> set[str]:
        # Checked from here: some sandboxes accept a write and then discard it.
        written = {name for name, path in self.writes.items() if path.exists() and path.read_text().endswith(WRITTEN)}
        return markers(output) | written


def markers(output: str) -> set[str]:
    return {line.removeprefix(MARKER) for line in output.splitlines() if line.startswith(MARKER)}


def merge(settings: Any, change: Any) -> Any:
    """Combine tables, extend lists and replace anything else."""
    if isinstance(settings, dict) and isinstance(change, dict):
        return settings | {key: merge(settings.get(key), value) for key, value in change.items()}
    return settings + change if isinstance(settings, list) and isinstance(change, list) else change


def listed(items: Iterable[str], last: str = "and") -> str:
    *rest, final = items
    return f"{', '.join(rest)} {last} {final}" if rest else final


def judge(sandbox: Sandbox, questions: tuple[Question, ...], baseline: set[str], found: set[str]) -> list[Check]:
    """Turn findings into checks. A leak always fails; a pass needs a working sandbox and a working probe."""
    status, detail = sandbox.status, sandbox.detail
    if status is Status.PASS and "files" not in found:
        lines = sandbox.output.split("\n")
        reason = next((line.strip() for line in reversed(lines) if line.strip()), "no output")
        status, detail = Status.UNAVAILABLE, f"the probe did not run: {reason}"
    checks = [Check("sandbox", status, detail)]
    for question in questions:
        leaked = [text for marker, text in question.targets.items() if marker in found]
        if leaked:
            result = Status.FAIL, f"could {question.verb} {listed(leaked)}"
        elif not question.targets.keys() <= baseline:
            result = Status.UNAVAILABLE, "also failed without a sandbox, so a block would prove nothing"
        elif status is Status.PASS and question.control in found:
            result = Status.PASS, f"could not {question.verb} {listed(question.targets.values(), 'or')}"
        else:
            result = Status.UNAVAILABLE, "not tested in a working sandbox"
        checks.append(Check(question.name, *result))
    return checks
