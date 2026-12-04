# Auto Balatro Co-Pilot Plugin

Workspace plugin for **Google Antigravity** that connects the `auto-balatro` MCP server (`stdio`) and loads Advisor-first Balatro co-play rules automatically whenever this repository is open.

## Included Customizations

- **MCP Server (`mcp_config.json`)**: Launches `uv run auto-balatro mcp` using portable workspace-relative path resolution.
- **Co-Pilot Rules (`rules/AGENTS.md`)**: Instructs the agent to rely on `<15ms` deterministic score/probability tools rather than mental math, visually highlight suggested plays via `balatro_highlight_suggestion`, and only execute game mutations when explicitly asked.
