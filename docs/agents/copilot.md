# Using Sluice with GitHub Copilot

This guide covers Copilot in VS Code and Copilot CLI running locally. Start by [installing the runtime](../../README.md#install-the-runtime-and-skills) and [building an evidence index](../../README.md#build-an-evidence-index).

## Install the skills

Copy [`sluice`](../../skills/sluice/) and [`sluice-evidence`](../../skills/sluice-evidence/) side by side into the project’s `.github/skills/` directory. If your Copilot surface already discovers both from `.agents/skills/`, use those copies. [Copilot skill discovery](https://docs.github.com/en/copilot/concepts/customizations/agent-skills#finding-and-storing-skills)

## Connect the evidence server

For **VS Code**, open the `MCP: Add Server` command and choose **Command (stdio)**. Call the server `sluice` and enter the launch command below. Choose a configuration location appropriate to your workspace. For private indexes or machine-specific paths, keep the configuration local. [VS Code MCP setup](https://code.visualstudio.com/docs/agent-customization/mcp-servers#add-a-server-by-url-or-command)

```sh
/absolute/path/to/sluice-skill/.venv/bin/sluice serve --index /absolute/path/to/index.json --repo example
```

For **Copilot CLI**, add this entry under `mcpServers` in your local project’s `.mcp.json`. Substitute the installed executable, the published index, and the repo ID from your Sluice configuration. [Copilot CLI MCP setup](https://docs.github.com/en/copilot/how-tos/copilot-cli/customize-copilot/add-mcp-servers#adding-per-repository-mcp-servers)

```json
{
  "mcpServers": {
    "sluice": {
      "type": "local",
      "command": "/absolute/path/to/sluice-skill/.venv/bin/sluice",
      "args": ["serve", "--index", "/absolute/path/to/index.json", "--repo", "example"],
      "tools": ["retrieve_similar_follies", "local_hotspots"]
    }
  }
}
```

Hosted Copilot sessions need the runtime and an authorized index in their own environment. Follow your project’s policies before making a private index available to a cloud runner. [Copilot cloud MCP setup](https://docs.github.com/en/copilot/how-tos/copilot-on-github/customize-copilot/configure-mcp-servers)

## Check the setup

Ask Copilot to use `sluice-evidence` on a real project path and check the tool call in the session:

> Use `sluice-evidence` to retrieve historical evidence for `src/example.py`. Report the bundle ID and any returned deltas. Keep the files as they are.

A response with `status: no_evidence` still confirms the tool ran. When scoring a patch with `sluice`, use the Python interpreter where Sluice is installed, such as `/absolute/path/to/sluice-skill/.venv/bin/python`.
