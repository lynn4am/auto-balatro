# AGENTS.md — Guide for AI Agents in `auto-balatro`

This repository contains both a live **Balatro Co-Pilot MCP Server** and its underlying **Lovely Lua Bridge + Python Scoring Engine**. Follow the section below that matches your current task.

---

## 1. Co-Playing Balatro with the User

When the user asks for advice, math, or help playing Balatro:

1. **Never Do Mental Math**: Always call `balatro_get_advice_context` (or `balatro_simulate_play`) first. The local engine computes exact scores across all legal plays (exhaustive up to 12-card hands), optimal Joker/hand ordering, multi-hand pace, smart-pause triggers, and hypergeometric discard probabilities in `~4–15ms`.
2. **Advisor-First Default & Checkpointed Autopilot**:
   - Summarize the best play, lethal status, left-to-right Joker/hand reorder gains, Glass/Gold/Blue-Seal/Purple-Seal trade-offs, Boss Blind hazards, and `$5`–`$25` interest thresholds concisely.
   - Call `balatro_highlight_suggestion` with `intent="play"` (Blue), `intent="discard"` (Red), or `intent="buy"` on Shop/Pack `target_area` (`shop_jokers`, `shop_vouchers`, `shop_boosters`, `pack`) to surface unmistakable in-game visual cues without ending the player's turn.
   - Only call `balatro_execute_action` when the user **explicitly** asks you to act (`play`, `discard`, `rearrange`, `buy`, `sell`, `reroll`, `select_blind`, `skip_blind`, `reroll_boss`, `continue_endless`, `cash_out`, `next_round`, `use_consumable`, `pack_action`, `start_run`). Use atomic `joker_order` / `hand_order` + concise `toast_text` on `play`/`discard`/`use_consumable`, and pass `auto_cash_out=True` on lethal `play` clears to land straight in Shop in one call.
   - When running multi-round autopilot, default to **Per-Ante Cruise** with low-noise narration: keep routine plays/discards/waits silent in chat (relying on in-game `toast_text`), and only post chat summaries for (1) 2-line post-Boss Ante recaps, (2) major Shop build pivots, and (3) mandatory pauses whenever `smart_pause_triggers` or `low_fps_warning` is present!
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
