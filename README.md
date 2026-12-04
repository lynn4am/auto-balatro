# auto-balatro

**Advisor-first AI Co-pilot & Model Context Protocol (MCP) Server for Balatro.**

`auto-balatro` lets an AI agent sit beside you in your live **Balatro** run—discussing builds, calculating exact scores and draw probabilities in milliseconds, popping up suggested plays directly in your hand, and optionally executing tedious actions on command.

Instead of relying on slow, brittle screen-capture Computer-Use (CUA) loops (~20–35s per turn), `auto-balatro` pairs a **<2ms non-intrusive Lua memory bridge** with a **~4ms deterministic Python scoring & hypergeometric probability engine**.

---

## Architecture Overview

```mermaid
flowchart LR
    subgraph Game["Balatro Process (LÖVE 11.x + Lovely)"]
        Patch["lovely.toml (In-Memory Patch)"]
        RPC["Non-Blocking LuaSocket JSON-RPC (127.0.0.1:12346)"]
        Patch --> RPC
    end

    subgraph Engine["auto-balatro (Python / uv)"]
        Client["RPC Client + Public-Info Firewall"]
        Calc["System 1: Exact 5-Phase Scorer & Outs Engine (~4ms)"]
        MCP["MCP Server (stdio, Advisor-First Tools)"]
        Client --> Calc --> MCP
    end

    subgraph Host["MCP Client (System 2, ~1-2s)"]
        Agent["Antigravity / Claude / Cursor"]
    end

    RPC <-->|"HTTP JSON-RPC (<2ms)"| Client
    MCP <-->|"MCP stdio"| Agent
```

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for deep-dive internals, scoring pipeline phases, and LÖVE2D runtime mechanics.

---

## Highlights

- **Pure-Lovely, Zero-SMODS Lua Bridge (`mods/auto-balatro-bridge`)**
  - Requires only [lovely-injector](https://github.com/ethangreen-dev/lovely-injector)—no `Steamodded` installation needed (while remaining compatible if you already use `Steamodded`).
  - **100% Vanilla Experience**: Preserves your audio, CRT shaders, VSync, and game speed untouched.
  - **Fair-Play Information Firewall**: Reads live scaling Joker counters and your currently highlighted hand cards in `<2ms`, while canonically sorting `G.deck` remaining cards and masking face-down cards (`facing == "back"`) so hidden draw order is never leaked.
- **Deterministic Tactical Engine (`~4–12ms`, Zero LLM Mental Arithmetic)**
  - Evaluates all legal 1–5 card plays (100% exhaustive up to 12-card Turtle Bean hands, plus structure-aware generation for mega-hands) per Balatro `1.0.1o`'s 5-phase scoring pipeline (Four Fingers, Shortcut, Splash, Stone/Wild/Glass/Steel cards, Steel/Stone Joker dynamic tallies, Red Seals, Hanging Chad / Photograph / Mime / Baron retriggers, Blueprint / Brainstorm chains, Baseball Card, Observatory, Plasma Deck, and Boss Blind rules).
  - Surfaces **left-to-right Joker & hand card ordering optimizations**, **value-maximizing lethal plays** (preserving Gold Cards or Blue Seals), unordered **`deck_summary`** across Shop/Pack phases, and **The Fool** (`last_tarot_planet`) memory.
  - Computes exact **hypergeometric discard probabilities** for both poker-hand draws and high-ante **value-card fishing** (Steel, Blue/Purple Seals, Glass, Baron Kings), Joker discard alerts (`Trading Card`, `Burnt Joker`, `Mail-In Rebate`, `Ramen`, `Yorick`), and **`$5`–`$25` interest budgets**.
- **Advisor-First MCP Tool Hierarchy**
  - `balatro_get_advice_context` *(Read-only)*: Single-call tactical briefing with pre-ranked plays, lethal checks, `WIN_SCREEN` detection, Standard Pack card labels, and draw odds.
  - `balatro_simulate_play` *(Read-only)*: Exact what-if simulator supporting both live hands and Shop/Buffoon-Pack full-slot Joker swap comparisons (`replace_joker_index` + auto-synthesized representative hands).
  - `balatro_highlight_suggestion` *(Non-destructive UI cue)*: Visually pops up recommended cards inside your live Balatro hand (triggering Balatro's native HUD preview) while leaving the Play/Discard click to you.
  - `balatro_execute_action` *(Opt-in execution)*: Rearranges cards/Jokers, plays, discards, shops, enters Endless Mode (`continue_endless`), or selects blinds only when you explicitly ask the agent to act.

---

## Prerequisites

1. **Steam version of Balatro** installed locally (macOS Apple Silicon & Intel supported out of the box; custom paths supported via `BALATRO_PATH` or `--balatro-path`).
   > *Note: This repository contains zero proprietary game code, binaries, or assets. Bring your own legally owned copy of Balatro.*
2. **Python 3.11+** and **[`uv`](https://docs.astral.sh/uv/)**.

---

## Quick Start

```bash
# 1. Install Python environment
uv sync

# 2. Download lovely-injector (macOS) & symlink auto-balatro-bridge into Balatro's Mods/ folder
uv run auto-balatro install-mod

# 3. Launch Balatro with the Lovely JSON-RPC bridge (idempotent; runs in background)
uv run auto-balatro launch --background

# 4. Verify live connection & inspect tactical advice from terminal
uv run auto-balatro status --advice
```

---

## Connecting Your AI Client (MCP)

### Google Antigravity (Zero-Config Workspace Plugin)
Opening this repository in **Antigravity** automatically discovers the bundled workspace plugin at `.agents/plugins/auto-balatro/`, mounting both the `auto-balatro` MCP server and co-pilot behavioral rules with zero manual path setup.

### Claude Desktop / Cursor / Claude Code
Add `auto-balatro` to your MCP configuration (`claude_desktop_config.json`, `.cursor/mcp.json`, or `.mcp.json`):

```json
{
  "mcpServers": {
    "auto-balatro": {
      "command": "uv",
      "args": [
        "--directory",
        "/absolute/path/to/auto-balatro",
        "run",
        "auto-balatro",
        "mcp"
      ]
    }
  }
}
```

---

## CLI & Environment Variables

| Command | Description |
| :--- | :--- |
| `uv run auto-balatro install-mod [--copy] [--force-download-lovely]` | Downloads `liblovely.dylib` (macOS) and links/copies `mods/auto-balatro-bridge` into `Mods/`. |
| `uv run auto-balatro launch [--background] [--port 12346]` | Injects `liblovely.dylib` and launches Balatro (skips cleanly if already running). |
| `uv run auto-balatro status [--advice]` | Checks `127.0.0.1:12346` health and optionally dumps pre-computed tactical analysis. |
| `uv run auto-balatro mcp` | Starts the `stdio` Model Context Protocol server. |

| Variable | Default | Description |
| :--- | :--- | :--- |
| `BALATRO_PATH` | Platform Steam default | Override path to `Balatro.app` or executable. |
| `LOVELY_PATH` | `<Balatro dir>/liblovely.dylib` | Override path to `lovely-injector` dynamic library. |
| `AUTO_BALATRO_HOST` | `127.0.0.1` | JSON-RPC bind/target host. |
| `AUTO_BALATRO_PORT` | `12346` | JSON-RPC bind/target port. |

---

## Development & Testing

```bash
uv sync --extra dev
uv run pytest -v
```

 Because `install-mod` symlinks `mods/auto-balatro-bridge` by default, any edits to Lua files under `mods/auto-balatro-bridge/src/` take effect immediately upon restarting Balatro.

## License

Released under the [MIT License](LICENSE).
