# AGENTS.md — Guide for AI Agents in `auto-balatro`

This repository contains both a live **Balatro Co-Pilot MCP Server** and its underlying **Lovely Lua Bridge + Python Scoring Engine**. Follow the section below that matches your current task.

---

## 1. Co-Playing Balatro with the User

When the user asks for advice, math, or help playing Balatro:

1. **Never Do Mental Math**: Always call `balatro_get_advice_context` (or `balatro_simulate_play`) first. The local engine computes exact scores across all $\le 218$ legal plays, optimal Joker/hand ordering, and hypergeometric discard probabilities in `~4ms`.
2. **Advisor-First Default**:
   - Summarize the best play, lethal status, left-to-right Joker/hand reorder gains, Gold Card / Blue Seal / Purple Seal value lines, and `$5`–`$25` interest thresholds concisely.
   - Call `balatro_highlight_suggestion` to pop up recommended cards directly in the live Balatro window without ending the player's turn.
   - Only call `balatro_execute_action` when the user **explicitly** asks you to execute an action (`play`, `discard`, `rearrange`, `buy`, `sell`, `reroll`, `select_blind`, `skip_blind`, `continue_endless`, `cash_out`, `next_round`, `use_consumable`, `pack_action`, `start_run`).
3. **Connection Recovery**: If `balatro_get_advice_context` returns `"connected": false`, run `uv run auto-balatro launch --background` to start Balatro with the Lovely bridge and retry.

---

## 2. Contributing & Modifying the Codebase

### Repository Layout
- `mods/auto-balatro-bridge/`: Pure-Lovely Lua mod injected into Balatro (`lovely.toml` + `src/*.lua`). Zero `Steamodded` requirement.
- `src/auto_balatro/`: Python 3.11+ package (`models.py`, `rpc_client.py`, `mcp_server.py`, `cli.py`, and `engine/`).
- `tests/`: Unit and async MCP integration tests (`uv run pytest -v`).
- `.agents/plugins/auto-balatro/`: Workspace-scoped Antigravity plugin (`plugin.json`, `mcp_config.json`, `rules/AGENTS.md`).

### Critical Invariants (Do Not Break)
1. **No Proprietary Game Files**: Never copy or commit `Balatro.love`, `Balatro.app`, `.dylib`, `.dll`, or `.so` files into git. Keep everything strictly MIT-licensed.
2. **Preserve Vanilla Player Settings**: Lua code in `mods/auto-balatro-bridge/` must never mute audio, disable CRT shaders, change game speed, or block mouse input.
3. **Public-Information Firewall**: By default (`include_hidden=false`), `state.lua` masks face-down cards (`facing == "back"`) and canonically sorts `G.deck` remaining cards so draw order is never leaked.
4. **Balatro `T.x` & Controller Lock Semantics**:
   - Vanilla Balatro's `G.CONTROLLER.locks` retains keys with value `false` (e.g., `locks.wipe = false`); always check `G.CONTROLLER.locked == true` rather than `next(G.CONTROLLER.locks) ~= nil`.
   - Vanilla `play_cards_from_highlighted` sorts played cards by `card.T.x`. Keep monotonic `T.x` assignment in `actions.lua` `rearrange`, and highlight cards *before* rearranging `G.hand`.
5. **Loopback Proxy Bypass**: `BalatroBridgeClient` in `rpc_client.py` sets `trust_env=False` for loopback hosts (`127.0.0.1` / `localhost`) so local SOCKS/HTTP proxies never intercept JSON-RPC traffic.

### Verification Workflow
- Run Python tests: `uv run pytest -v`
- Reload Lua changes: `mods/auto-balatro-bridge` is symlinked into Balatro's `Mods/` directory by `uv run auto-balatro install-mod`; restart the Balatro process to reload edited `.lua` files.
