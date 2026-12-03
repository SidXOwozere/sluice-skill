# Using Sluice with Claude Code

This guide covers Claude Code running locally. Start by [installing the runtime](../../README.md#install-the-runtime-and-skills) and [building an evidence index](../../README.md#build-an-evidence-index).

## Install the skills

Copy [`sluice`](../../skills/sluice/) and [`sluice-evidence`](../../skills/sluice-evidence/) side by side into the project’s `.claude/skills/` directory. Use `~/.claude/skills/` if you want them in your local projects on this machine. [Claude Code skill discovery](https://code.claude.com/docs/en/skills#choose-where-skills-load)

## Connect the evidence server

From the project you want to review, register Sluice for your local checkout. Substitute the installed executable, the published index, and the repo ID from your Sluice configuration.

```sh
claude mcp add --transport stdio --scope local sluice -- \
  /absolute/path/to/sluice-skill/.venv/bin/sluice serve \
  --index /absolute/path/to/index.json --repo example
```

The local scope keeps the launch command in your Claude Code settings for this project. Use `claude mcp get sluice` to check the connection. [Claude Code MCP setup](https://code.claude.com/docs/en/mcp#option-3-add-a-local-stdio-server)

## Check the setup

Open Claude Code in that project and try a read-only prompt:

> `/sluice-evidence` Retrieve historical evidence for `src/example.py` before a refactor. Report the bundle ID and any returned deltas. Keep the files as they are.

Choose a real project path. A response with `status: no_evidence` still confirms the tool ran. When you use `/sluice` to score a patch, run its scoring command with the Python interpreter where Sluice is installed, such as `/absolute/path/to/sluice-skill/.venv/bin/python`.
