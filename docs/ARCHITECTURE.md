# Architecture & Internals

This document explains the system design, module boundaries, scoring pipeline, and runtime injection mechanics of `auto-balatro`.

---

## 1. Design Philosophy: System 1 + System 2 Co-Play

Playing Balatro through a screen-capture Computer-Use Agent (CUA) suffers from two compounding bottlenecks:
1. **Perception & Actuation Overhead (15–30s)**: Capturing frames, recognizing card modifiers visually (while dynamic scaling Joker values remain hidden unless hovered one by one), and clicking pixel coordinates sequentially.
2. **LLM Combinatorial Math Failure (10–20s)**: Asking an LLM to mentally evaluate $\sum_{k=1}^{5}\binom{8}{k} = 218$ card subsets across multi-stage additive/multiplicative triggers wastes thousands of reasoning tokens and frequently miscalculates lethal thresholds.

`auto-balatro` separates responsibilities into three layers:

1. **In-Process Lua Bridge (`<2ms`)**: Reads Balatro's live Lua state table `G` directly inside `love.update(dt)` over non-blocking `LuaSocket` JSON-RPC (`127.0.0.1:12346`), and executes semantic UI actions without interrupting 60fps rendering.
2. **Deterministic Local Engine — System 1 (`~4ms`)**: Enumerates all legal plays, evaluates exact 5-phase scores, searches for optimal left-to-right Joker/hand ordering, and computes exact hypergeometric discard probabilities and interest tiers.
3. **MCP Co-Pilot — System 2 (`~1–2s`)**: Receives a compact, pre-calculated tactical briefing via MCP `stdio`, focusing 100% of the LLM's intelligence on high-level build pivots, economy trade-offs, Boss Blind preparation, and human collaboration.

---

## 2. Module Breakdown

### A. In-Game Lua Bridge (`mods/auto-balatro-bridge/`)

| File | Responsibility |
| :--- | :--- |
| `lovely.toml` | Registers `auto_balatro.*` modules into `package.preload` and patches `main.lua` right after `G:update(dt)` inside a `pcall` guard so bridge errors can never crash a live run. |
| `src/init.lua` | Lazily initializes the TCP listener on the first frame, installs a macOS virtual-display `MONITOR_DIMS` guard before `G:start_up()`, and leaves all player audio, shader, VSync, and speed settings untouched. |
| `src/server.lua` | Non-blocking (`settimeout(0)`) HTTP/1.1 JSON-RPC 2.0 server with chunked `send_all` delivery, client-disconnect socket probing on `pending_job`, and a frame-polling state machine for asynchronous animation settlement. |
| `src/state.lua` | Bridge schema `v4` state extractor: run metadata, blinds (including `can_reroll_boss`), poker hand levels, `most_played_poker_hand`, hand, Jokers (with `blueprint_compat`), consumables, shop, booster packs, `full_deck_summary`, and live Joker UI text (cleaning up temporary `DynaText` nodes). Implements the **public-information firewall** and `is_base_queue_idle()`. |
| `src/actions.lua` | Implements `health`, `get_state`, `start_run`, `highlight` (color-coded `play`/`discard`/`buy` cues across Hand, Shop, and Booster Packs + non-blocking CJK-safe pixel toasts), `rearrange` (monotonic `card.T.x`), compound atomic `play`/`discard`/`use_consumable`, `select_blind`, `skip_blind`, `reroll_boss`, `continue_endless`, `cash_out`, `next_round`, `reroll`, `buy` (with `can_use_consumeable` pre-check), `sell`, and `pack_action`. |
| `src/json.lua` | Self-contained pure-Lua JSON encoder/decoder with `Inf`/`NaN` safety (`1e308`) for high-ante endless runs. |

### B. Host Python Engine & MCP Server (`src/auto_balatro/`)

| File | Responsibility |
| :--- | :--- |
| `config.py` | Cross-platform discovery of Balatro paths, Lovely binaries (`liblovely.dylib` / `version.dll` / `liblovely.so`), and `Mods/` directory across macOS, Windows, and Linux. |
| `rpc_client.py` | Persistent async/sync JSON-RPC 2.0 client; sets `trust_env=False` on loopback addresses (`127.0.0.1`) so system SOCKS/HTTP proxies never intercept local game traffic. |
| `models.py` | Pydantic domain models (`GameStateModel`, `CardModel`, `FullDeckSummaryModel`, etc.) with helpers for Stone cards, Wild cards, Smeared suits, Pareidolia face checks, and `blueprint_compat`. |
| `audit.py` | Automated predicted-vs-actual score audit for `play` actions: flags `>1%` non-RNG divergences as `score_audit_mismatch` and appends anonymized diagnostics to `~/.local/share/auto-balatro/score_audit.jsonl`. |
| `engine/hand_eval.py` | Exact 12-hand evaluator (`Flush Five` down to `High Card`) supporting `Four Fingers` (independent 4-card flush + 5-card straight Straight Flushes), `Shortcut` gap straights, `Splash`, and Stone card co-scoring. |
| `engine/scorer.py` | 5-phase Balatro `1.0.1o` deterministic scorer (`context.before` scaling/reset modeling, `blueprint_compat`-aware Blueprint/Brainstorm chains, exact Blackboard semantics, Boss Blind hazard warnings) + `suggest_optimal_joker_order` and exact scoring-card `k!` `suggest_optimal_hand_order` optimizers. |
| `engine/probabilities.py` | Exact hypergeometric (`math.comb`) discard draw probabilities for Flush, Straight, Trips/Quads, high-ante value-card fishing, and core singleton pair-ups, plus Joker discard alerts and `$5`–`$25` interest budgets. |
| `engine/advisor.py` | Combines player-highlighted hand evaluation, 12-card exhaustive + mega-hand candidate ranking, Glass/Gold/Blue-Seal value preservation, `multi_hand_pace`, and deterministic `smart_pause_triggers` into a compact JSON briefing. |
| `mcp_server.py` | `stdio` MCP server exposing 4 capability-tiered tools (`balatro_get_advice_context`, `balatro_simulate_play`, `balatro_highlight_suggestion`, `balatro_execute_action`), schema/mtime staleness checks, and live score auditing. |
| `cli.py` | Cross-platform CLI entrypoints (`install-mod`, idempotent `launch`, `status`, `mcp`). |

---

## 3. Under-the-Hood Runtime Mechanics

### 1. Zero-Modification Binary Injection (`DYLD_INSERT_LIBRARIES`)
On macOS, Steam's `Balatro.app/Contents/MacOS/love` is an `adhoc`-signed universal (`arm64` + `x86_64`) Mach-O binary without Hardened Runtime library validation. `auto-balatro launch` clears quarantine extended attributes (`xattr -cr`) on `liblovely.dylib` and injects it via `DYLD_INSERT_LIBRARIES`. Launching Balatro directly from Steam without the env var runs 100% unmodded vanilla Balatro.

### 2. In-Memory Lua Patching (`Lovely`)
`liblovely.dylib` hooks LuaJIT's `luaL_loadbuffer` at startup, reading `Mods/auto-balatro-bridge/lovely.toml`. When `Balatro.love`'s `main.lua` loads into memory, Lovely preloads `auto_balatro.*` and appends our protected `update(dt)` call right after `G:update(dt)` without modifying `Balatro.love` on disk.

### 3. Frame-Cooperative Async Action Settlement
LÖVE2D runs a single-threaded 60Hz `love.update(dt)` -> `love.draw()` loop. Blocking inside `love.update` would freeze animations. Instead:
- Read/instant endpoints (`health`, `get_state`, `highlight`, `rearrange`) execute and reply on the same frame in `<2ms`.
- Transition endpoints (`play`, `discard`, `buy`, `select_blind`, `cash_out`, etc.) invoke the native `G.FUNCS.*` callback and register a non-blocking `pending_job.check` closure. Balatro renders smooth 60fps animations while `server.lua` checks each frame until `G.CONTROLLER.locked == false`, `G.GAME.STOP_USE == 0`, and `G.STATE_COMPLETE == true` before sending the settled state response.

### 4. Physical `card.T.x` Ordering Invariant
When `G.FUNCS.play_cards_from_highlighted` fires in vanilla Balatro, it sorts `G.hand.highlighted` by visual x-coordinate (`a.T.x < b.T.x`), not by array index. Therefore:
- `actions.lua`'s `rearrange` updates `area.cards`, assigns monotonic `T.x` coordinates immediately, and re-sorts `G.hand.highlighted` so same-frame plays evaluate in exact rearranged order.
- `balatro_highlight_suggestion` highlights target `Card` references *before* rearranging `G.hand`, ensuring selected cards remain highlighted at their newly optimized positions.
