-- Co-pilot Action Dispatcher for auto-balatro (MIT License)
-- Advisor-first: includes non-destructive `highlight` & `rearrange`, plus opt-in execution endpoints.

local state_mod = require("auto_balatro.state")

local M = {}

local function err_resp(code_name, message)
  return {
    ok = false,
    error_code = code_name,
    message = message,
  }
end

local function ok_immediate(extra)
  local data = state_mod.get_gamestate()
  if type(extra) == "table" then
    for k, v in pairs(extra) do
      data[k] = v
    end
  end
  return { ok = true, result = data }
end

local function ok_deferred(check_fn, timeout_sec)
  return {
    ok = true,
    deferred = true,
    timeout = timeout_sec or 10.0,
    check = check_fn,
  }
end

local function area_contains(area, card)
  if not area or type(area.cards) ~= "table" or not card then
    return false
  end
  for _, c in ipairs(area.cards) do
    if c == card then
      return true
    end
  end
  return false
end

-- Helper: highlight specific 0-based indices in G.hand safely (respecting Cerulean Bell forced_selection).
-- If `preserve_order == true` and `indices` is non-ascending (e.g. [3, 2] for Hanging Chad or [7, 1] for Death),
-- locally swaps those target cards within their occupied G.hand slots and refreshes monotonic T.x so vanilla
-- Balatro's left-to-right T.x sort matches the exact order requested by the caller!
local function apply_hand_highlight(indices, clear_first, preserve_order)
  if not G or not G.hand or type(G.hand.cards) ~= "table" then
    return false, "Hand is not available right now"
  end

  local limit = (G.hand.config and G.hand.config.highlighted_limit) or 5
  local deduped = {}
  local seen_idx = {}
  for _, idx0 in ipairs(indices) do
    if type(idx0) ~= "number" or math.floor(idx0) ~= idx0 or idx0 < 0 or idx0 >= #G.hand.cards then
      return false, "Invalid hand card index: " .. tostring(idx0)
    end
    if not seen_idx[idx0] then
      seen_idx[idx0] = true
      deduped[#deduped + 1] = idx0
    end
  end
  indices = deduped

  if #indices > limit then
    return false, string.format("Cannot highlight %d cards (limit is %d)", #indices, limit)
  end

  if preserve_order and #indices >= 2 then
    local is_ascending = true
    for i = 1, #indices - 1 do
      if indices[i] > indices[i + 1] then
        is_ascending = false
        break
      end
    end
    if not is_ascending then
      local ordered_objs = {}
      local sorted_slots = {}
      for i, idx0 in ipairs(indices) do
        ordered_objs[i] = G.hand.cards[idx0 + 1]
        sorted_slots[i] = idx0
      end
      table.sort(sorted_slots)
      for i, slot0 in ipairs(sorted_slots) do
        G.hand.cards[slot0 + 1] = ordered_objs[i]
      end
      for i = 1, #G.hand.cards do
        if G.hand.cards[i].T then
          G.hand.cards[i].T.x = (G.hand.T and G.hand.T.x or 0) + (i - 1) * 1.1
        end
      end
      G.hand:set_ranks()
      G.hand:align_cards()
      indices = sorted_slots
    end
  end

  if clear_first ~= false then
    G.hand:unhighlight_all()
  end

  -- Check if a forced_selection card is already taking up a slot and isn't in indices
  local wanted = {}
  for _, idx0 in ipairs(indices) do
    wanted[G.hand.cards[idx0 + 1]] = true
  end

  local forced_extra = 0
  for _, hc in ipairs(G.hand.highlighted or {}) do
    if not wanted[hc] then
      forced_extra = forced_extra + 1
    end
  end

  if #indices + forced_extra > limit then
    return false, "Forced-selection card (e.g. Cerulean Bell) prevents selecting all requested cards within limit"
  end

  for _, idx0 in ipairs(indices) do
    local card = G.hand.cards[idx0 + 1]
    if card and not card.highlighted then
      G.hand:add_to_highlighted(card)
    end
  end

  if G.STATE == G.STATES.SELECTING_HAND then
    table.sort(G.hand.highlighted, function(a, b)
      return (a.T and a.T.x or 0) < (b.T and b.T.x or 0)
    end)
    G.hand:parse_highlighted()
  end

  return true, nil
end

-- ============================================================================
-- Endpoints
-- ============================================================================

local ENDPOINTS = {}

ENDPOINTS.health = function(_params)
  return {
    ok = true,
    result = {
      status = "ok",
      mod = "auto-balatro-bridge",
      version = "0.2.0",
      bridge_schema_version = state_mod.BRIDGE_SCHEMA_VERSION,
      phase = state_mod.get_state_name(G and G.STATE),
      ready_for_input = state_mod.is_ready_for_input(),
    },
  }
end

ENDPOINTS.get_state = function(params)
  params = params or {}
  return {
    ok = true,
    result = state_mod.get_gamestate({ include_hidden = (params.include_hidden == true) }),
  }
end

-- Start a new run (`deck`: e.g. "b_red", `stake`: 1..8, optional `seed`)
ENDPOINTS.start_run = function(params)
  params = params or {}
  if not G or not G.FUNCS or not G.FUNCS.start_run then
    return err_resp("NOT_ALLOWED", "Game is not ready to start a run")
  end
  local deck_key = params.deck or "b_red"
  if string.sub(deck_key, 1, 2) ~= "b_" then
    deck_key = "b_" .. string.lower(deck_key)
  end
  if G.P_CENTERS and G.P_CENTERS[deck_key] and type(Back) == "function" then
    G.GAME.viewed_back = Back(G.P_CENTERS[deck_key])
  end
  local stake = tonumber(params.stake) or 1
  if G.OVERLAY_MENU and G.FUNCS.exit_overlay_menu then
    pcall(G.FUNCS.exit_overlay_menu)
  end
  G.FUNCS.start_run(nil, { stake = stake, seed = params.seed })
  if params.wait == false then
    return ok_immediate({ action_performed = "start_run", settled = false })
  end
  return ok_deferred(function()
    if not state_mod.is_ready_for_input() then
      return false
    end
    return (G.STATE == G.STATES.BLIND_SELECT and G.blind_select_opts ~= nil)
      or (G.STATE == G.STATES.SELECTING_HAND and G.hand and #G.hand.cards > 0)
  end, 12.0)
end

-- Advisor signature action: visually pop up / highlight recommended cards in hand WITHOUT playing/discarding!
ENDPOINTS.highlight = function(params)
  params = params or {}
  if not G or (G.STATE ~= G.STATES.SELECTING_HAND and not state_mod.is_pack_state(G.STATE)) then
    return err_resp("INVALID_STATE", "Can only highlight hand cards during SELECTING_HAND or booster pack phase")
  end
  local cards = params.cards or {}
  if type(cards) ~= "table" then
    return err_resp("BAD_REQUEST", "`cards` must be an array of 0-based hand indices")
  end
  local ok, msg = apply_hand_highlight(cards, params.clear_first)
  if not ok then
    return err_resp("BAD_REQUEST", msg)
  end
  return ok_immediate({ action_performed = "highlight" })
end

-- Rearrange hand, jokers, or consumables (0-based permutation)
ENDPOINTS.rearrange = function(params)
  params = params or {}
  local target = params.target -- "jokers" | "hand" | "consumables"
  local order = params.order
  if type(target) ~= "string" or type(order) ~= "table" then
    return err_resp("BAD_REQUEST", "Provide `target` ('jokers'|'hand'|'consumables') and `order` (0-based permutation)")
  end

  local area = nil
  if target == "jokers" then
    area = G and G.jokers
  elseif target == "hand" then
    if G.STATE ~= G.STATES.SELECTING_HAND and not state_mod.is_pack_state(G.STATE) then
      return err_resp("INVALID_STATE", "Can only rearrange hand during hand selection or pack phase")
    end
    area = G and G.hand
  elseif target == "consumables" then
    area = G and G.consumeables
  else
    return err_resp("BAD_REQUEST", "Unknown rearrange target: " .. tostring(target))
  end

  if not area or type(area.cards) ~= "table" then
    return err_resp("NOT_ALLOWED", "Target card area is empty or unavailable")
  end

  local n = #area.cards
  if #order ~= n then
    return err_resp("BAD_REQUEST", string.format("Order length (%d) must match current %s count (%d)", #order, target, n))
  end

  local seen = {}
  local new_cards = {}
  for i, idx0 in ipairs(order) do
    if type(idx0) ~= "number" or idx0 < 0 or idx0 >= n or seen[idx0] then
      return err_resp("BAD_REQUEST", "Invalid or duplicate index in permutation: " .. tostring(idx0))
    end
    seen[idx0] = true
    new_cards[i] = area.cards[idx0 + 1]
  end

  for i = 1, n do
    area.cards[i] = new_cards[i]
    -- Ensure monotonic T.x immediately so same-frame play_cards_from_highlighted sorts left-to-right accurately!
    if area.cards[i].T then
      area.cards[i].T.x = (area.T and area.T.x or 0) + (i - 1) * 1.1
    end
  end

  area:set_ranks()
  area:align_cards()
  if target == "hand" and G.STATE == G.STATES.SELECTING_HAND and G.hand.highlighted and #G.hand.highlighted > 0 then
    table.sort(G.hand.highlighted, function(a, b)
      return a.T.x < b.T.x
    end)
    G.hand:parse_highlighted()
  end

  return ok_immediate({ action_performed = "rearrange" })
end

-- Play cards (either specified 0-based `cards` or currently highlighted cards if `cards` omitted)
ENDPOINTS.play = function(params)
  params = params or {}
  if not G or G.STATE ~= G.STATES.SELECTING_HAND then
    return err_resp("INVALID_STATE", "Not in SELECTING_HAND phase")
  end
  if not state_mod.is_ready_for_input() then
    return err_resp("BUSY", "Game animations are still settling")
  end

  if type(params.cards) == "table" then
    if #params.cards == 0 then
      return err_resp("BAD_REQUEST", "Must specify at least 1 card to play")
    end
    local ok, msg = apply_hand_highlight(params.cards, true, true)
    if not ok then
      return err_resp("BAD_REQUEST", msg)
    end
  end

  if not G.hand.highlighted or #G.hand.highlighted == 0 then
    return err_resp("BAD_REQUEST", "No cards highlighted to play")
  end

  local play_btn = G.buttons and UIBox:get_UIE_by_ID("play_button", G.buttons.UIRoot)
  if not play_btn then
    return err_resp("INTERNAL_ERROR", "Play button UI element not found")
  end

  local prev_hands_left = G.GAME.current_round.hands_left
  G.FUNCS.play_cards_from_highlighted(play_btn)

  if params.wait == false then
    return ok_immediate({ action_performed = "play", settled = false })
  end

  return ok_deferred(function()
    if G.STATE == G.STATES.GAME_OVER then
      return true
    end
    if not state_mod.is_ready_for_input() then
      return false
    end
    if G.STATE == G.STATES.ROUND_EVAL then
      return true
    end
    if G.STATE == G.STATES.SELECTING_HAND and G.GAME.current_round.hands_left < prev_hands_left and G.hand and #G.hand.cards > 0 then
      return true
    end
    return false
  end, 15.0)
end

-- Discard cards
ENDPOINTS.discard = function(params)
  params = params or {}
  if not G or G.STATE ~= G.STATES.SELECTING_HAND then
    return err_resp("INVALID_STATE", "Not in SELECTING_HAND phase")
  end
  if not state_mod.is_ready_for_input() then
    return err_resp("BUSY", "Game animations are still settling")
  end
  if (G.GAME.current_round.discards_left or 0) <= 0 then
    return err_resp("NOT_ALLOWED", "No discards remaining this round")
  end

  if type(params.cards) == "table" then
    if #params.cards == 0 then
      return err_resp("BAD_REQUEST", "Must specify at least 1 card to discard")
    end
    local ok, msg = apply_hand_highlight(params.cards, true)
    if not ok then
      return err_resp("BAD_REQUEST", msg)
    end
  end

  if not G.hand.highlighted or #G.hand.highlighted == 0 then
    return err_resp("BAD_REQUEST", "No cards highlighted to discard")
  end

  local discard_btn = G.buttons and UIBox:get_UIE_by_ID("discard_button", G.buttons.UIRoot)
  if not discard_btn then
    return err_resp("INTERNAL_ERROR", "Discard button UI element not found")
  end

  local prev_discards = G.GAME.current_round.discards_left
  G.FUNCS.discard_cards_from_highlighted(discard_btn)

  if params.wait == false then
    return ok_immediate({ action_performed = "discard", settled = false })
  end

  return ok_deferred(function()
    if not state_mod.is_ready_for_input() then
      return false
    end
    return G.STATE == G.STATES.SELECTING_HAND and G.GAME.current_round.discards_left < prev_discards and G.hand and #G.hand.cards > 0
  end, 10.0)
end

-- Blind selection & skip
ENDPOINTS.select_blind = function(params)
  params = params or {}
  if not G or G.STATE ~= G.STATES.BLIND_SELECT then
    return err_resp("INVALID_STATE", "Not in BLIND_SELECT phase")
  end
  local on_deck = G.GAME and G.GAME.blind_on_deck
  if not on_deck or not G.blind_select_opts then
    return err_resp("NOT_ALLOWED", "Blind selection UI not ready")
  end
  local pane = G.blind_select_opts[string.lower(on_deck)]
  local btn = pane and pane:get_UIE_by_ID("select_blind_button")
  if not btn then
    return err_resp("INTERNAL_ERROR", "select_blind_button not found")
  end
  G.FUNCS.select_blind(btn)
  if params.wait == false then
    return ok_immediate({ action_performed = "select_blind", settled = false })
  end
  return ok_deferred(function()
    return state_mod.is_ready_for_input() and G.STATE == G.STATES.SELECTING_HAND and G.hand and #G.hand.cards > 0
  end, 10.0)
end

ENDPOINTS.skip_blind = function(params)
  params = params or {}
  if not G or G.STATE ~= G.STATES.BLIND_SELECT then
    return err_resp("INVALID_STATE", "Not in BLIND_SELECT phase")
  end
  local on_deck = G.GAME and G.GAME.blind_on_deck
  if not on_deck or on_deck == "Boss" then
    return err_resp("NOT_ALLOWED", "Cannot skip Boss blind")
  end
  local pane = G.blind_select_opts and G.blind_select_opts[string.lower(on_deck)]
  local tag_el = pane and pane:get_UIE_by_ID("tag_" .. on_deck)
  local skip_btn = tag_el and tag_el.children and tag_el.children[2]
  if not skip_btn then
    return err_resp("INTERNAL_ERROR", "Skip blind button not found")
  end
  G.FUNCS.skip_blind(skip_btn)
  if params.wait == false then
    return ok_immediate({ action_performed = "skip_blind", settled = false })
  end
  return ok_deferred(function()
    if not state_mod.is_ready_for_input() then
      return false
    end
    return (G.STATE == G.STATES.BLIND_SELECT and G.GAME.blind_on_deck ~= on_deck) or state_mod.is_pack_state(G.STATE)
  end, 10.0)
end

-- Dismiss Ante 8 victory overlay to continue into Endless Mode
ENDPOINTS.continue_endless = function(params)
  params = params or {}
  if not G or not G.GAME or G.GAME.won ~= true or G.OVERLAY_MENU == nil then
    return err_resp("INVALID_STATE", "Win overlay is not currently active")
  end
  if not G.FUNCS or type(G.FUNCS.exit_overlay_menu) ~= "function" then
    return err_resp("INTERNAL_ERROR", "exit_overlay_menu callback not available")
  end
  G.FUNCS.exit_overlay_menu()
  if params.wait == false then
    return ok_immediate({ action_performed = "continue_endless", settled = false })
  end
  return ok_deferred(function()
    return G.OVERLAY_MENU == nil and state_mod.is_ready_for_input()
  end, 8.0)
end

-- Cash out after beating blind -> enters SHOP
ENDPOINTS.cash_out = function(params)
  params = params or {}
  if not G or G.STATE ~= G.STATES.ROUND_EVAL then
    return err_resp("INVALID_STATE", "Not in ROUND_EVAL phase")
  end
  G.FUNCS.cash_out({ config = {} })
  if params.wait == false then
    return ok_immediate({ action_performed = "cash_out", settled = false })
  end
  return ok_deferred(function()
    return state_mod.is_ready_for_input() and G.STATE == G.STATES.SHOP and G.shop_jokers ~= nil
  end, 10.0)
end

-- Leave shop -> next blind select
ENDPOINTS.next_round = function(params)
  params = params or {}
  if not G or G.STATE ~= G.STATES.SHOP then
    return err_resp("INVALID_STATE", "Not in SHOP phase")
  end
  G.FUNCS.toggle_shop({})
  if params.wait == false then
    return ok_immediate({ action_performed = "next_round", settled = false })
  end
  return ok_deferred(function()
    return state_mod.is_ready_for_input() and G.STATE == G.STATES.BLIND_SELECT and G.blind_select_opts ~= nil
  end, 10.0)
end

-- Reroll shop
ENDPOINTS.reroll = function(params)
  params = params or {}
  if not G or G.STATE ~= G.STATES.SHOP then
    return err_resp("INVALID_STATE", "Not in SHOP phase")
  end
  local cost = (G.GAME.current_round and G.GAME.current_round.reroll_cost) or 0
  local max_debt = G.GAME.bankrupt_at or 0
  if (G.GAME.dollars - cost) < max_debt then
    return err_resp("NOT_ALLOWED", string.format("Insufficient funds to reroll (cost $%d, have $%d)", cost, G.GAME.dollars))
  end
  G.FUNCS.reroll_shop(nil)
  if params.wait == false then
    return ok_immediate({ action_performed = "reroll", settled = false })
  end
  return ok_deferred(function()
    local rerolling = G.CONTROLLER and G.CONTROLLER.locks and G.CONTROLLER.locks.shop_reroll
    return (not rerolling) and state_mod.is_base_queue_idle() and state_mod.is_ready_for_input() and G.STATE == G.STATES.SHOP
  end, 6.0)
end

-- Buy from shop (`area`: "jokers"|"vouchers"|"boosters", `index`: 0-based, `buy_and_use`: optional bool)
ENDPOINTS.buy = function(params)
  params = params or {}
  if not G or G.STATE ~= G.STATES.SHOP then
    return err_resp("INVALID_STATE", "Not in SHOP phase")
  end
  local area_name = params.area or "jokers"
  local idx0 = params.index
  if type(idx0) ~= "number" then
    return err_resp("BAD_REQUEST", "Provide 0-based `index` and `area` ('jokers'|'vouchers'|'boosters')")
  end

  local area = nil
  if area_name == "jokers" then
    area = G.shop_jokers
  elseif area_name == "vouchers" then
    area = G.shop_vouchers
  elseif area_name == "boosters" then
    area = G.shop_booster
  else
    return err_resp("BAD_REQUEST", "Unknown shop area: " .. tostring(area_name))
  end

  if not area or not area.cards or not area.cards[idx0 + 1] then
    return err_resp("BAD_REQUEST", "Invalid shop card index: " .. tostring(idx0))
  end

  local card = area.cards[idx0 + 1]
  local max_debt = G.GAME.bankrupt_at or 0
  if (G.GAME.dollars - (card.cost or 0)) < max_debt then
    return err_resp("NOT_ALLOWED", string.format("Not enough money ($%d < $%d)", G.GAME.dollars, card.cost or 0))
  end

  if area_name == "vouchers" or area_name == "boosters" then
    local mock_btn = { config = { ref_table = card, id = "buy_and_use" } }
    if card.children and card.children.buy_button and card.children.buy_button.definition then
      mock_btn = card.children.buy_button.definition
    end
    G.FUNCS.use_card(mock_btn)
  else
    local btn_id = (params.buy_and_use == true) and "buy_and_use" or nil
    local mock_btn = { config = { ref_table = card, id = btn_id } }
    local ok_buy = G.FUNCS.buy_from_shop(mock_btn)
    if ok_buy == false then
      return err_resp("NOT_ALLOWED", "No slot space available to buy this item")
    end
  end

  if params.wait == false then
    return ok_immediate({ action_performed = "buy", settled = false })
  end

  return ok_deferred(function()
    if not state_mod.is_ready_for_input() or not state_mod.is_base_queue_idle() then
      return false
    end
    if area_name == "boosters" then
      return state_mod.is_pack_state(G.STATE) and G.pack_cards and #G.pack_cards.cards > 0
    end
    local gone = (card.REMOVED == true) or (not area_contains(area, card))
    return gone and G.STATE == G.STATES.SHOP
  end, 8.0)
end

-- Sell a Joker or Consumable (`target`: "jokers"|"consumables", `index`: 0-based)
ENDPOINTS.sell = function(params)
  params = params or {}
  local target = params.target or "jokers"
  local idx0 = params.index
  if type(idx0) ~= "number" then
    return err_resp("BAD_REQUEST", "Provide `target` ('jokers'|'consumables') and 0-based `index`")
  end
  local area = (target == "jokers" and G.jokers) or (target == "consumables" and G.consumeables) or nil
  if not area or not area.cards or not area.cards[idx0 + 1] then
    return err_resp("BAD_REQUEST", "Invalid sell index")
  end
  local card = area.cards[idx0 + 1]
  if card.ability and card.ability.eternal then
    return err_resp("NOT_ALLOWED", "Cannot sell an Eternal card")
  end
  G.FUNCS.sell_card({ config = { ref_table = card } })

  if params.wait == false then
    return ok_immediate({ action_performed = "sell", settled = false })
  end
  return ok_deferred(function()
    local gone = (card.REMOVED == true) or (not area_contains(area, card))
    return gone and state_mod.is_base_queue_idle() and state_mod.is_ready_for_input()
  end, 5.0)
end

-- Use a held consumable (`index`: 0-based, optional `hand_cards`: 0-based indices; preserves left-to-right order for Death)
ENDPOINTS.use_consumable = function(params)
  params = params or {}
  local idx0 = params.index
  if type(idx0) ~= "number" or not G.consumeables or not G.consumeables.cards or not G.consumeables.cards[idx0 + 1] then
    return err_resp("BAD_REQUEST", "Invalid consumable `index`")
  end
  if type(params.hand_cards) == "table" then
    local ok, msg = apply_hand_highlight(params.hand_cards, true, true)
    if not ok then
      return err_resp("BAD_REQUEST", msg)
    end
  end
  local card = G.consumeables.cards[idx0 + 1]
  if not card:can_use_consumeable() then
    return err_resp("NOT_ALLOWED", "Consumable cannot be used right now (check target card selection requirements)")
  end
  G.FUNCS.use_card({ config = { ref_table = card } }, true, true)
  if params.wait == false then
    return ok_immediate({ action_performed = "use_consumable", settled = false })
  end
  return ok_deferred(function()
    local consumed = (card.REMOVED == true) or (not area_contains(G.consumeables, card))
    return consumed and state_mod.is_base_queue_idle() and state_mod.is_ready_for_input()
  end, 8.0)
end

-- Pick or skip in an open Booster Pack (`skip`: bool, or `index`: 0-based pack card + optional `hand_cards`)
ENDPOINTS.pack_action = function(params)
  params = params or {}
  if not G or not state_mod.is_pack_state(G.STATE) then
    return err_resp("INVALID_STATE", "No booster pack is currently open")
  end
  if params.skip == true then
    G.FUNCS.skip_booster({})
    return ok_deferred(function()
      return state_mod.is_base_queue_idle() and state_mod.is_ready_for_input() and not state_mod.is_pack_state(G.STATE)
    end, 8.0)
  end

  local idx0 = params.index
  if type(idx0) ~= "number" or not G.pack_cards or not G.pack_cards.cards or not G.pack_cards.cards[idx0 + 1] then
    return err_resp("BAD_REQUEST", "Invalid pack card `index`")
  end
  if type(params.hand_cards) == "table" then
    local ok, msg = apply_hand_highlight(params.hand_cards, true, true)
    if not ok then
      return err_resp("BAD_REQUEST", msg)
    end
  end

  local card = G.pack_cards.cards[idx0 + 1]
  if card.ability and (card.ability.set == "Tarot" or card.ability.set == "Spectral" or card.ability.set == "Planet") then
    if not card:can_use_consumeable() then
      return err_resp("NOT_ALLOWED", "Pack consumable requires valid `hand_cards` target selection first")
    end
  end

  local prev_choices = G.GAME.pack_choices or 1
  G.FUNCS.use_card({ config = { ref_table = card } })

  return ok_deferred(function()
    if not state_mod.is_ready_for_input() or not state_mod.is_base_queue_idle() then
      return false
    end
    return (not state_mod.is_pack_state(G.STATE)) or ((G.GAME.pack_choices or 0) < prev_choices)
  end, 8.0)
end

function M.dispatch(method, params)
  local handler = ENDPOINTS[method]
  if not handler then
    return err_resp("METHOD_NOT_FOUND", "Unknown RPC method: " .. tostring(method))
  end
  local ok, res = pcall(handler, params)
  if not ok then
    return err_resp("INTERNAL_ERROR", tostring(res))
  end
  return res
end

return M
