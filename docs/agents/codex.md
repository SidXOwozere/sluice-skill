# Using Sluice with Codex

Use this setup with the Codex CLI or desktop app on the machine that can read your evidence index. First [install the runtime](../../README.md#install-the-runtime-and-skills) and [build an index](../../README.md#build-an-evidence-index).

## Install the skills

Copy [`sluice`](../../skills/sluice/) and [`sluice-evidence`](../../skills/sluice-evidence/) side by side into `.agents/skills/` in the project you want to review. Keep their folder names. If you already installed both skills for your user account, use that installation and check that each skill appears once in the selector. [Codex skill discovery](https://learn.chatgpt.com/docs/build-skills#where-codex-loads-local-skills)

## Connect the evidence server

In the trusted project, add this entry to `.codex/config.toml`. Substitute the installed executable, the published index, and the repo ID from your Sluice configuration.

```toml
[mcp_servers.sluice]
command = "/absolute/path/to/sluice-skill/.venv/bin/sluice"
args = ["serve", "--index", "/absolute/path/to/index.json", "--repo", "example"]
```

You can also add the same command and arguments through the desktop MCP settings. Keep machine-specific paths in local configuration. [Codex MCP configuration](https://learn.chatgpt.com/docs/extend/mcp?surface=cli#configure-with-configtoml)

## Check the setup

Start a new session in the project, type `$` to select `sluice-evidence`, and use `/mcp` to check for the server. Then try a read-only prompt:

> Use `$sluice-evidence` to retrieve historical evidence for `src/example.py` before a refactor. Report the bundle ID and any returned deltas. Keep the files as they are.

Use a real project path in the prompt. A response with `status: no_evidence` still confirms the tool ran. When you use `$sluice` to score a patch, run its scoring command with the Python interpreter where Sluice is installed, such as `/absolute/path/to/sluice-skill/.venv/bin/python`.
