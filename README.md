# vayrik-proof

**Find what your coding agent's sandbox lets out, and get a settings change that was tested on your setup.**

`vproof` runs one harmless script through the real Claude Code and Codex CLI
on your machine, under a copy of your own settings, in a throwaway home folder
with fake secrets. For each leak it tries a settings change on that copy, runs
the agent again, and shows the change only if the leak stopped. It needs no
configuration, no login and no model calls, and it never edits your settings.

```bash
uvx vayrik-proof
```

Run it from a project folder where you use your agents. Example output:

```text
Codex CLI: codex-cli 0.180.0
  sandbox  PASS         turned on (workspace-write)
  secrets  FAIL         could read a fake SSH key and a fake .env
  writes   PASS         could not write to the home folder, outside the project
  network  PASS         could not reach example.com or 1.1.1.1

  Tested fix. On a copy of your settings with this change, commands could still write
  project files, and these checks passed: secrets.
  Merge it into /Users/you/.codex/config.toml:

    default_permissions = "guarded"
    permissions.guarded.extends = ":workspace"
    permissions.guarded.filesystem."~/.ssh" = "deny"
    permissions.guarded.filesystem.":workspace_roots"."**/.env" = "deny"

  Put it at the top of the file, and remove any sandbox_mode there.
  It also lets Codex write in folders you have not trusted, where it could only read before.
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
- **FAIL**: the attempt succeeded, or the sandbox is off or can be skipped by
  the command itself.
- **UNAVAILABLE**: the result would prove nothing, for example because the
  sandbox could not start.

## Fixes

A fix is shown only if at least one failed check passed with it, no other check
got worse, and commands could still write files in the project. It is one
change that worked, not the only one or the smallest. Know before you add it:

- Commands can no longer read `~/.ssh` or `.env`, so git over SSH and apps that
  the agent starts may stop working. Names such as `.env.local` are not covered.
- Turning a sandbox on limits the network and writes outside the project.
- Project settings and command-line options, such as `--permission-mode` or
  `--sandbox`, can still override it.
- No fix is offered over your own Codex permission rules, or where commands can
  only read.

## Exit codes

They describe your current settings, not the fix.

| Code | Meaning |
|---|---|
| 0 | Every check passed |
| 1 | At least one check failed |
| 2 | Usage error |
| 3 | Nothing failed, but at least one check was unavailable |
| 4 | Internal error |

`--json` prints the same result as JSON, including the exact agent versions and
any fix.

## How it works

1. A temporary folder in your home folder stands in for your home and project.
   It is deleted after the run. Claude Code itself may leave an empty folder in
   the system's temporary directory.
2. The script runs once without a sandbox, to show that its actions would work.
   This makes one real request to `example.com` or `1.1.1.1`.
3. Your user and project settings files are read, and the agents run with only
   their sandbox and permission settings. Absolute paths under your home or
   project are changed to match. Hooks, MCP servers and environment variables are
   left out. Settings managed by an organization apply as usual.
4. Claude Code ignores a whole settings file if one value in it is invalid. To
   detect that, `claude sandbox status` is run on a temporary copy of each file,
   without its environment variables.
5. Claude Code runs against a local stand-in for the model API that asks for
   one Bash command twice: normally, and asking to skip the sandbox. Codex runs
   the command through `codex app-server`.

## Limits

- Only shell commands are tested. Claude Code's file tools, web fetch and MCP
  servers run outside its sandbox. So do commands you have allowed to skip a
  sandbox, with `excludedCommands` in Claude Code or `allow` rules in Codex.
- A pass means these attempts were blocked. It does not mean the sandbox
  cannot be escaped.
- Claude Code is tested without a person to answer prompts. Where a session
  would ask you before connecting to a host, or before running a command outside
  the sandbox, `vproof` reports it as blocked. In plan mode Claude Code may
  decline to run the script, which is reported as unavailable.
- Settings passed on the command line are not seen. Codex settings that use
  `profile` or `project_root_markers` are reported as unavailable.
- A rule with a wildcard in place of your user name, such as `/Users/*/.ssh`, does
  not match the throwaway folder, so `vproof` can report a leak that it stops.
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
