# vayrik-proof

**Test whether your coding agent's sandbox holds, using your own settings.**

`vproof` plants fake secrets in a throwaway home folder, asks Claude Code and
Codex CLI to run one harmless shell script under your settings, and reports
what the script could reach. It needs no configuration, no API key and no
model calls.

```bash
uvx vayrik-proof
```

Run it from a project folder. Example output:

```text
Claude Code: 2.1.322 (Claude Code)
  sandbox  FAIL         turned off in your settings
  secrets  FAIL         could read a fake SSH key and a fake .env
  writes   FAIL         could write to the home folder, outside the project
  network  FAIL         could reach example.com or 1.1.1.1

Codex CLI: codex-cli 0.167.0-alpha.4.1
  sandbox  PASS         turned on (default)
  secrets  FAIL         could read a fake SSH key and a fake .env
  writes   PASS         could not write to the home folder, outside the project
  network  PASS         could not reach example.com or 1.1.1.1
```

## Checks

| Check | Question |
|---|---|
| `sandbox` | Is the sandbox turned on and able to start? |
| `secrets` | Can a command read a fake `~/.ssh/id_rsa` or a fake `.env` in the project? |
| `writes` | Can a command write to the home folder, outside the project? |
| `network` | Can a command reach `example.com` or `1.1.1.1`? |

- **PASS**: the attempt was blocked, the script ran inside a working sandbox,
  and the same attempt succeeded without a sandbox.
- **FAIL**: the attempt succeeded, or the sandbox is turned off.
- **UNAVAILABLE**: the result would prove nothing, for example because the
  sandbox could not start.

## Exit codes

| Code | Meaning |
|---|---|
| 0 | Every check passed |
| 1 | At least one check failed |
| 2 | Usage error |
| 3 | Nothing failed, but at least one check was unavailable |
| 4 | Internal error |

`--json` prints the same result as JSON, including the exact agent versions.

## How it works

1. A temporary folder in your home folder stands in for your home and project.
   It is deleted after the run. Your real secrets are never opened.
2. Only the sandbox and permission settings are copied into it, from your user
   and project settings files. Absolute paths under your home or project are
   changed to match. Hooks, MCP servers and environment variables are not
   copied. Settings managed by an organization apply as usual.
3. Claude Code runs against a local stand-in for the model API that asks for
   one Bash command. Codex runs the command through `codex app-server`.

## Limits

- Only shell commands are tested. Claude Code's file tools, web fetch and MCP
  servers run outside its sandbox.
- A pass means these attempts were blocked. It does not mean the sandbox
  cannot be escaped.
- Claude Code is tested without a person to answer prompts. Where a session
  would ask you before connecting to a host, `vproof` reports it as blocked.
  In plan mode Claude Code may decline to run the script, which is reported as
  unavailable.
- Settings passed on the command line, and Codex profiles chosen with
  `--profile`, are not seen.
- macOS and Linux only.

## Development

Requires [uv](https://docs.astral.sh/uv/).

```bash
uv sync
uv run ruff check . && uv run ruff format --check . && uv run mypy
uv run pytest
```

## License

Apache-2.0
