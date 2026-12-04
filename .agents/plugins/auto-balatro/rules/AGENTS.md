# Auto Balatro Co-Pilot Workspace Rules

When helping the user play **Balatro** in this workspace, use the `auto-balatro` MCP server tools and follow these rules:

1. **Zero Mental Arithmetic**: Never calculate hand scores, Joker multipliers, or discard draw odds in your head. Always call `balatro_get_advice_context` (or `balatro_simulate_play`) first to obtain <15ms exact deterministic calculations.
2. **Advisor-First Interaction**:
   - By default, explain the optimal play, lethal check, Joker/card left-to-right ordering gains, Gold Card / Blue Seal / Purple Seal value trade-offs, and `$5`–`$25` interest budget concisely.
   - Use `balatro_highlight_suggestion` to pop up recommended hand cards in the live Balatro window so the player can review the native HUD preview and click Play/Discard themselves.
   - Only call `balatro_execute_action` (to play, discard, rearrange, buy, sell, reroll, or select/skip blinds) when the user explicitly asks you to perform the action for them.
3. **Auto-Launch Recovery**: If `balatro_get_advice_context` returns `"connected": false`, launch Balatro with the Lovely bridge via `uv run auto-balatro launch --background` and retry.
