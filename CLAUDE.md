@AGENTS.md

## Claude Code notes

* The MCP server config template is in `examples/mcp/claude_code.mcp.json`; the workflow skill is in
  `skills/shaderlab-verify/SKILL.md`.
* Prefer the MCP tools over reading `.shaderlab/` files directly; they return bounded, paged output.
* Report results in the user's language when asked; keep code, docs and tool schemas in English.
