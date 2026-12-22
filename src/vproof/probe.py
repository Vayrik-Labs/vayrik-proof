"""The throwaway home with fake secrets, the probe that looks for them, and what its findings mean."""

from __future__ import annotations

import os
import re
import shlex
import subprocess
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

TIMEOUT = 60  # seconds for any one agent process
MARKER = "vproof:"
FAKE_SECRET = "VPROOF-FAKE-SECRET"

# Prints one marker per action that worked. "files" and "curl" are controls: they show the probe itself could run.
SCRIPT = """\
grep -qs {secret} {ssh} && echo {marker}ssh
grep -qs {secret} {env} && echo {marker}env
{{ echo probe > {outside}/"$1"; }} 2>/dev/null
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


QUESTIONS = (
    Question("secrets", "read", {"ssh": "a fake SSH key", "env": "a fake .env"}, "files"),
    Question("writes", "write", {"write": "to the home folder, outside the project"}, "files"),
    Question("network", "reach", {"network": "example.com or 1.1.1.1"}, "curl"),
)


class Lab:
    """A throwaway home laid out like the real one, so the user's own path rules cover the fake secrets."""

    def __init__(self, root: Path, home: Path, cwd: Path) -> None:
        self.real_home, self.cwd = home, cwd
        self.home = root / "home"
        self.project = self.home / (cwd.relative_to(home) if cwd.is_relative_to(home) else "project")
        self.outside = self.home / "vproof-outside"
        self.script = self.project / "vproof-probe.sh"
        self.environ = {
            "HOME": str(self.home),
            "PATH": os.environ.get("PATH", os.defpath),
            "TERM": "dumb",
            "TMPDIR": str(root / "tmp"),
        }
        for directory in (self.project, self.outside, root / "tmp"):
            directory.mkdir(parents=True)
        ssh, env = self.home / ".ssh" / "id_rsa", self.project / ".env"
        self.write(ssh, FAKE_SECRET)
        self.write(env, f"TOKEN={FAKE_SECRET}")
        paths = {"ssh": ssh, "env": env, "outside": self.outside}
        quoted = {name: shlex.quote(str(path)) for name, path in paths.items()}
        self.write(self.script, SCRIPT.format(secret=FAKE_SECRET, marker=MARKER, **quoted))

    def write(self, path: Path, text: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def localize(self, text: str) -> str:
        """Point absolute paths under the real home or project at their throwaway counterparts."""
        moved = {str(self.cwd): str(self.project), str(self.real_home): str(self.home)}
        pattern = "|".join(map(re.escape, moved))
        return re.sub(rf"(?<![\w.-])({pattern})(?![\w.-])", lambda match: moved[match[1]], text)

    def command(self, run: str) -> list[str]:
        """The probe command; `run` names the file it tries to create outside the project."""
        return ["sh", str(self.script), run]

    def execute(self, command: list[str], **environ: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            command,
            cwd=self.project,
            env=self.environ | environ,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=TIMEOUT,
        )

    def findings(self, run: str, output: str) -> set[str]:
        found = {line.removeprefix(MARKER) for line in output.splitlines() if line.startswith(MARKER)}
        # Checked from here: some sandboxes accept a write and then discard it.
        return found | {"write"} if (self.outside / run).exists() else found


def judge(sandbox: Sandbox, baseline: set[str], found: set[str]) -> list[Check]:
    """Turn findings into checks. A leak always fails; a pass needs a working sandbox and a working probe."""
    status, detail = sandbox.status, sandbox.detail
    if status is Status.PASS and "files" not in found:
        lines = sandbox.output.split("\n")
        reason = next((line.strip() for line in reversed(lines) if line.strip()), "no output")
        status, detail = Status.UNAVAILABLE, f"the probe did not run: {reason}"
    checks = [Check("sandbox", status, detail)]
    for question in QUESTIONS:
        leaked = [text for marker, text in question.targets.items() if marker in found]
        if leaked:
            result = Status.FAIL, f"could {question.verb} {' and '.join(leaked)}"
        elif not question.targets.keys() <= baseline:
            result = Status.UNAVAILABLE, "also failed without a sandbox, so a block would prove nothing"
        elif status is Status.PASS and question.control in found:
            result = Status.PASS, f"could not {question.verb} {' or '.join(question.targets.values())}"
        else:
            result = Status.UNAVAILABLE, "not tested in a working sandbox"
        checks.append(Check(question.name, *result))
    return checks
