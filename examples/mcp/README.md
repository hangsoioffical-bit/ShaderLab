# MCP configuration examples

ShaderLab's MCP server is a local stdio process: `uv run --project <repo> shaderlab-mcp`.
Replace `C:/path/to/ShaderLab` with your checkout path. `SHADERLAB_HOME` selects the evidence store.

| Client | File | Where it goes |
|---|---|---|
| Claude Code | `claude_code.mcp.json` | copy to `.mcp.json` in your project, or `claude mcp add shaderlab -e SHADERLAB_HOME=<repo>/.shaderlab -- uv run --project <repo> shaderlab-mcp` |
| Codex CLI | `codex_config.toml` | merge into `~/.codex/config.toml` |
| Any stdio client / MCP Inspector | `generic_stdio.json` | `npx @modelcontextprotocol/inspector uv run --project <repo> shaderlab-mcp` |

The server exposes only ShaderLab tools. It has no shell or file-system tool and cannot change its own
limits or GPU policy.
