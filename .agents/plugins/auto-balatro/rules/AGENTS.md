# Auto Balatro Co-Pilot Workspace Rules

When helping the user play **Balatro** in this workspace, use the `auto-balatro` MCP server tools and follow these rules:

1. **Zero Mental Arithmetic**: Never calculate hand scores, Joker multipliers, or discard draw odds in your head. Always call `balatro_get_advice_context` (or `balatro_simulate_play`) first to obtain exact deterministic calculations, `multi_hand_pace`, and `smart_pause_triggers`.
2. **Advisor-First Interaction & Checkpointed Autopilot**:
   - By default, explain the optimal play, lethal check, Joker/card left-to-right ordering gains, Glass/Gold/Blue-Seal/Purple-Seal value trade-offs, Boss Blind hazards, and `$5`–`$25` interest budget concisely.
   - Use `balatro_highlight_suggestion` with `intent="play"` (Blue), `intent="discard"` (Red), or `intent="buy"` on Shop/Pack `target_area` (`shop_jokers`, `shop_vouchers`, `shop_boosters`, `pack`) so the player sees unambiguous native highlights and floating cues directly in Balatro.
   - Only call `balatro_execute_action` when the user explicitly asks you to perform the action for them. Prefer atomic `joker_order` / `hand_order` + short `toast_text` on `play` / `discard` / `use_consumable`, and pass `auto_cash_out=True` on lethal `play` clears to enter Shop in one call.
   - During multi-round autopilot, default to **Per-Ante Cruise** with low-noise narration: keep routine plays, discards, and waits silent in chat (using in-game `toast_text`), reporting only (1) 2-line post-Boss Ante summaries, (2) major Shop build pivots, and (3) mandatory pauses whenever `smart_pause_triggers` or `low_fps_warning` is present (S-tier Joker with full slots, Spectral Pack, build-counter Boss Blind, Boss-prep power gap, scarce Glass shatter risk, survival danger, or Obelisk/Ride the Bus/The Ox hazard).
3. **Auto-Launch Recovery**: If `balatro_get_advice_context` returns `"connected": false`, launch Balatro with the Lovely bridge via `uv run auto-balatro launch --background` and retry.
