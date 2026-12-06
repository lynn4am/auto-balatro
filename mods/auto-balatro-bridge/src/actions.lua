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

local function ok_deferred(check_fn, timeout_sec, extra_fn)
  return {
    ok = true,
    deferred = true,
    timeout = timeout_sec or 10.0,
    check = check_fn,
    extra_fn = extra_fn,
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

-- UTF-8 safe truncation so non-ASCII toasts (CJK / suit symbols) are never split mid-character.
local function utf8_truncate(str, max_chars)
  local s = tostring(str or ""):gsub("^%s+", ""):gsub("%s+$", "")
  if s == "" then
    return ""
  end
  local i = 1
  local len = #s
  local count = 0
  while i <= len do
    local b = string.byte(s, i)
    local char_len = 1
    if b >= 240 then
      char_len = 4
    elseif b >= 224 then
      char_len = 3
    elseif b >= 192 then
      char_len = 2
    end
    count = count + 1
    if count > max_chars then
      return s:sub(1, i - 1) .. "..."
    end
    i = i + char_len
  end
  return s
end

-- Active non-blocking native toast state driven by raw wall-clock `dt` in `love.update(dt)`.
-- Decoupled from `G.E_MANAGER` and `G.TIMERS.TOTAL` so toast lifetime is 100% invariant across
-- 0.5x / 1x / 2x / 4x `GAMESPEED`, combo `G.ACC`, pause, and `G.E_MANAGER:clear_queue()`.
local _toast = nil

local function dismiss_active_toast()
  if _toast then
    local old = _toast.box
    _toast = nil
    pcall(function()
      if old and not old.REMOVED then
        old:remove()
      end
    end)
  end
end

function M.update_toast(dt)
  if not _toast then
    return
  end
  local t = _toast
  if (not t.box) or t.box.REMOVED or (G and t.stage ~= G.STAGE) then
    dismiss_active_toast()
    return
  end

  local step = tonumber(dt) or 0.016
  if step < 0 then
    step = 0
  elseif step > 0.25 then
    -- Clamp lag spikes (e.g. window drag / app switch) so toasts don't vanish abruptly
    step = 0.25
  end

  t.elapsed = t.elapsed + step
  if t.elapsed >= t.hold then
    if not t.fading then
      t.fading = true
      pcall(function()
        if t.dyna then
          t.dyna:pop_out(4)
        end
      end)
    end
    local fade_t = (t.elapsed - t.hold) / t.fade_dur
    local alpha = math.max(0, 1 - fade_t)
    t.cover_col[4] = math.min(1, 2 * alpha)
    t.text_col[4] = alpha
    if alpha <= 0 then
      dismiss_active_toast()
    end
  end
end

function M.get_toast_metrics()
  if not _toast or not _toast.box or _toast.box.REMOVED then
    return nil
  end
  local b = _toast.box
  local rw = (G and G.ROOM_ATTACH and G.ROOM_ATTACH.T and G.ROOM_ATTACH.T.w) or (G and G.TILE_W) or 20
  local rh = (G and G.ROOM_ATTACH and G.ROOM_ATTACH.T and G.ROOM_ATTACH.T.h) or (G and G.TILE_H) or 11.5
  local bx, by, bw, bh = b.T.x or 0, b.T.y or 0, b.T.w or 0, b.T.h or 0
  return {
    mode = _toast.mode,
    x = math.floor(bx * 100 + 0.5) / 100,
    y = math.floor(by * 100 + 0.5) / 100,
    w = math.floor(bw * 100 + 0.5) / 100,
    h = math.floor(bh * 100 + 0.5) / 100,
    room_w = math.floor(rw * 100 + 0.5) / 100,
    room_h = math.floor(rh * 100 + 0.5) / 100,
    elapsed = math.floor(_toast.elapsed * 1000 + 0.5) / 1000,
    hold = _toast.hold,
    in_bounds = (bx >= 0 and by >= 0 and (bx + bw) <= rw and (by + bh) <= rh),
  }
end

-- Native, non-blocking, viewport-clamped pixel banner (`can_collide = false`, wall-clock timed).
-- Modes:
--   - `"stage"` (default for executing actions): fixed safe banner in the clean gap below `G.jokers`,
--     horizontally centered over the right play stage (clear of left HUD, never flies off with moving/dying cards).
--   - `"near"` (for static Advisor `highlight` cues): one-shot snapshot position near `anchor` with
--     automatic top-edge downward flip and full 4-side viewport clamping, statically mounted on `G.ROOM_ATTACH`.
local function show_toast(text, colour_key, anchor, hold, mode)
  if not G or not G.ROOM_ATTACH or not UIBox or not DynaText then
    return
  end
  local clean = utf8_truncate(text, 34)
  if clean == "" then
    return
  end

  pcall(function()
    dismiss_active_toast()

    local base_col = G.C.BLUE
    if colour_key == "red" then
      base_col = G.C.RED
    elseif colour_key == "gold" then
      base_col = G.C.GOLD
    elseif colour_key == "green" then
      base_col = G.C.GREEN
    elseif colour_key == "purple" then
      base_col = G.C.PURPLE
    elseif colour_key == "white" then
      base_col = G.C.UI.TEXT_DARK
    end

    local cover_col = copy_table(base_col)
    local text_col = copy_table(G.C.WHITE)
    local hold_sec = math.max(0.4, tonumber(hold) or 2.0)
    local resolved_mode = (mode == "near" and anchor ~= nil) and "near" or "stage"

    local picked_font = (G.LANG and G.LANG.font) or nil
    if clean:find("[\128-\255]") ~= nil and G.FONTS then
      if G.FONTS[2] and G.FONTS[2].FONT then
        picked_font = G.FONTS[2]
      elseif G.FONTS[9] and G.FONTS[9].FONT then
        picked_font = G.FONTS[9]
      end
    end

    local dyna_cfg = {
      scale = 0.52,
      string = clean,
      colours = { text_col },
      float = true,
      shadow = true,
      silent = true,
      pop_in = 0,
      pop_in_rate = 8,
    }
    if picked_font then
      dyna_cfg.font = picked_font
    end
    local dyna_obj = DynaText(dyna_cfg)

    local box = UIBox({
      T = { 0, 0, 0, 0 },
      definition = {
        n = G.UIT.ROOT,
        config = {
          align = "cm",
          padding = 0.12,
          r = 0.12,
          emboss = 0.05,
          colour = cover_col,
        },
        nodes = {
          { n = G.UIT.O, config = { draw_layer = 1, object = dyna_obj } },
        },
      },
      config = {
        align = "tli",
        offset = { x = 0, y = 0 },
        major = G.ROOM_ATTACH,
        bond = "Strong",
        can_collide = false,
      },
    })
    box.attention_text = true

    local bw = (box.T and box.T.w) or 2.5
    local bh = (box.T and box.T.h) or 0.65
    local room_w = (G.ROOM_ATTACH.T and G.ROOM_ATTACH.T.w) or G.TILE_W or 20
    local room_h = (G.ROOM_ATTACH.T and G.ROOM_ATTACH.T.h) or G.TILE_H or 11.5

    local in_run = (G.STAGE == G.STAGES.RUN)
    local safe_left = 0.3
    if in_run and G.jokers and G.jokers.T and type(G.jokers.T.x) == "number" then
      safe_left = math.max(0.3, G.jokers.T.x - 0.1)
    end
    local safe_right = math.max(safe_left, room_w - bw - 0.3)
    local safe_top = 0.25
    local safe_bottom = math.max(safe_top, room_h - bh - 0.25)

    local tx, ty
    if resolved_mode == "near" then
      local at = anchor.VT or anchor.T
      if type(at) == "table" and type(at.x) == "number" and type(at.y) == "number" then
        local ax, ay = at.x, at.y
        local aw, ah = at.w or 0, at.h or 0
        tx = ax + aw * 0.5 - bw * 0.5
        local above_y = ay - bh - 0.28
        if above_y < 0.35 then
          -- Near top edge (e.g. Jokers/Consumables): automatically flip underneath!
          ty = ay + ah + 0.22
        else
          ty = above_y
        end
      else
        resolved_mode = "stage"
      end
    end

    if resolved_mode == "stage" then
      local stage_cx = room_w * 0.6
      if in_run and G.play and G.play.T and type(G.play.T.x) == "number" then
        stage_cx = G.play.T.x + (G.play.T.w or 0) * 0.5
      elseif in_run and G.jokers and G.jokers.T and type(G.jokers.T.x) == "number" then
        stage_cx = G.jokers.T.x + (G.jokers.T.w or 0) * 0.5
      end
      tx = stage_cx - bw * 0.5
      if in_run and G.jokers and G.jokers.T and type(G.jokers.T.h) == "number" then
        ty = (G.jokers.T.y or 0) + G.jokers.T.h + 0.14
      else
        ty = 0.45
      end
    end

    -- Universal 4-side viewport safe-zone clamp (never clips off top/bottom/right or covers left score HUD)
    tx = math.max(safe_left, math.min(safe_right, tx))
    ty = math.max(safe_top, math.min(safe_bottom, ty))

    box:set_alignment({
      major = G.ROOM_ATTACH,
      type = "tli",
      offset = { x = tx, y = ty },
      bond = "Strong",
    })
    box:align_to_major()
    box:recalculate()
    box:hard_set_VT()
    dyna_obj:pulse(0.35)

    _toast = {
      box = box,
      dyna = dyna_obj,
      cover_col = cover_col,
      text_col = text_col,
      elapsed = 0,
      hold = hold_sec,
      fade_dur = 0.35,
      fading = false,
      mode = resolved_mode,
      stage = G.STAGE,
    }
  end)
end

-- Reusable safe permutation helper for `jokers`, `hand`, or `consumables`.
local function apply_rearrange(target, order)
  if type(target) ~= "string" or type(order) ~= "table" then
    return false, "BAD_REQUEST", "Provide `target` ('jokers'|'hand'|'consumables') and `order` (0-based permutation)"
  end

  local area = nil
  if target == "jokers" then
    area = G and G.jokers
  elseif target == "hand" then
    if G.STATE ~= G.STATES.SELECTING_HAND and not state_mod.is_pack_state(G.STATE) then
      return false, "INVALID_STATE", "Can only rearrange hand during hand selection or pack phase"
    end
    area = G and G.hand
  elseif target == "consumables" then
    area = G and G.consumeables
  else
    return false, "BAD_REQUEST", "Unknown rearrange target: " .. tostring(target)
  end

  if not area or type(area.cards) ~= "table" then
    return false, "NOT_ALLOWED", "Target card area is empty or unavailable"
  end

  local n = #area.cards
  if #order ~= n then
    return false, "BAD_REQUEST", string.format("Order length (%d) must match current %s count (%d)", #order, target, n)
  end

  local seen = {}
  local new_cards = {}
  for i, idx0 in ipairs(order) do
    if type(idx0) ~= "number" or math.floor(idx0) ~= idx0 or idx0 < 0 or idx0 >= n or seen[idx0] then
      return false, "BAD_REQUEST", "Invalid or duplicate index in permutation: " .. tostring(idx0)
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
      return (a.T and a.T.x or 0) < (b.T and b.T.x or 0)
    end)
    G.hand:parse_highlighted()
  end

  return true, nil, nil
end

-- Map original pre-rearrange 0-based hand indices through an optional `hand_order` permutation
-- so callers can pass BOTH `cards` (original indices) and `hand_order` atomically without index drift.
local function apply_compound_hand_setup(cards, hand_order, clear_first, preserve_order)
  if not G or not G.hand or type(G.hand.cards) ~= "table" then
    return false, "INVALID_STATE", "Hand is not available right now"
  end

  local resolved_objs = nil
  if type(cards) == "table" then
    resolved_objs = {}
    local seen = {}
    for _, idx0 in ipairs(cards) do
      if type(idx0) ~= "number" or math.floor(idx0) ~= idx0 or idx0 < 0 or idx0 >= #G.hand.cards then
        return false, "BAD_REQUEST", "Invalid hand card index: " .. tostring(idx0)
      end
      if not seen[idx0] then
        seen[idx0] = true
        resolved_objs[#resolved_objs + 1] = G.hand.cards[idx0 + 1]
      end
    end
  end

  if type(hand_order) == "table" then
    local ok_r, code_r, msg_r = apply_rearrange("hand", hand_order)
    if not ok_r then
      return false, code_r, msg_r
    end
  end

  if resolved_objs ~= nil then
    local mapped = {}
    for _, obj in ipairs(resolved_objs) do
      for i, c in ipairs(G.hand.cards) do
        if c == obj then
          mapped[#mapped + 1] = i - 1
          break
        end
      end
    end
    -- If `hand_order` was explicitly supplied, keep its physical left-to-right order; otherwise allow `preserve_order`.
    local should_preserve = preserve_order and (type(hand_order) ~= "table")
    return true, nil, mapped, should_preserve
  end

  return true, nil, nil, preserve_order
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
  local res = {
    status = "ok",
    mod = "auto-balatro-bridge",
    version = "0.4.1",
    bridge_schema_version = state_mod.BRIDGE_SCHEMA_VERSION,
    fps = state_mod.live_fps,
    phase = state_mod.get_state_name(G and G.STATE),
    ready_for_input = state_mod.is_ready_for_input(),
  }
  local toast_m = M.get_toast_metrics()
  if toast_m then
    res.active_toast = toast_m
  end
  return {
    ok = true,
    result = res,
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

-- Advisor signature action: visually highlight recommended cards in hand, Shop, or Booster Pack!
-- Supports `target_area` ('hand'|'shop_jokers'|'shop_vouchers'|'shop_boosters'|'pack'),
-- `intent` ('play'|'discard'|'buy'), optional `joker_order`, `hand_order`, and native `toast_text`.
ENDPOINTS.highlight = function(params)
  params = params or {}
  local target_area = params.target_area or "hand"
  local intent = params.intent or (target_area == "hand" and "play" or "buy")

  if type(params.joker_order) == "table" then
    local ok_j, code_j, msg_j = apply_rearrange("jokers", params.joker_order)
    if not ok_j then
      return err_resp(code_j, msg_j)
    end
  end

  if target_area == "hand" then
    if not G or (G.STATE ~= G.STATES.SELECTING_HAND and not state_mod.is_pack_state(G.STATE)) then
      return err_resp("INVALID_STATE", "Can only highlight hand cards during SELECTING_HAND or booster pack phase")
    end
    local cards = params.cards or {}
    if type(cards) ~= "table" then
      return err_resp("BAD_REQUEST", "`cards` must be an array of 0-based hand indices")
    end

    local ok_setup, code_setup, mapped_or_msg, should_preserve =
      apply_compound_hand_setup(cards, params.hand_order, params.clear_first, intent == "play")
    if not ok_setup then
      return err_resp(code_setup, mapped_or_msg)
    end

    local ok_h, msg_h = apply_hand_highlight(mapped_or_msg or {}, params.clear_first, should_preserve)
    if not ok_h then
      return err_resp("BAD_REQUEST", msg_h)
    end

    for _, hc in ipairs(G.hand.highlighted or {}) do
      pcall(function()
        hc:juice_up(0.25, 0.25)
      end)
    end

    local toast = params.toast_text
    if (toast == nil or toast == "") and #(mapped_or_msg or {}) > 0 then
      toast = (intent == "discard") and "AI: DISCARD" or "AI: PLAY"
    end
    if toast and toast ~= "" then
      local col = (intent == "discard") and "red" or "blue"
      show_toast(toast, col, G.hand, 2.2, "near")
    end

    return ok_immediate({
      action_performed = "highlight",
      highlight_intent = intent,
      target_area = target_area,
    })
  end

  -- Shop & Booster Pack visual cue: uses `area:add_to_highlighted(card)` so native BUY/USE stays open!
  local area = nil
  local is_shop_area = false
  if target_area == "shop_jokers" then
    area = G and G.shop_jokers
    is_shop_area = true
  elseif target_area == "shop_vouchers" then
    area = G and G.shop_vouchers
    is_shop_area = true
  elseif target_area == "shop_boosters" then
    area = G and G.shop_booster
    is_shop_area = true
  elseif target_area == "pack" then
    area = G and G.pack_cards
  else
    return err_resp("BAD_REQUEST", "Unknown target_area: " .. tostring(target_area))
  end

  if is_shop_area and (not G or G.STATE ~= G.STATES.SHOP) then
    return err_resp("INVALID_STATE", "Can only highlight shop items during SHOP phase")
  end
  if target_area == "pack" and (not G or not state_mod.is_pack_state(G.STATE)) then
    return err_resp("INVALID_STATE", "Can only highlight pack cards while a booster pack is open")
  end
  if not area or type(area.cards) ~= "table" then
    return err_resp("NOT_ALLOWED", "Target card area is empty or unavailable")
  end

  local indices = params.cards
  if type(indices) ~= "table" then
    if type(params.index) == "number" then
      indices = { params.index }
    else
      return err_resp("BAD_REQUEST", "Provide `cards` (array of 0-based indices) or `index`")
    end
  end

  if is_shop_area then
    for _, sa in ipairs({ G.shop_jokers, G.shop_vouchers, G.shop_booster }) do
      if sa and sa.unhighlight_all then
        pcall(function()
          sa:unhighlight_all()
        end)
      end
    end
  elseif area.unhighlight_all then
    pcall(function()
      area:unhighlight_all()
    end)
  end

  local picked_cards = {}
  for _, idx0 in ipairs(indices) do
    if type(idx0) ~= "number" or math.floor(idx0) ~= idx0 or idx0 < 0 or idx0 >= #area.cards then
      return err_resp("BAD_REQUEST", string.format("Invalid %s index: %s", target_area, tostring(idx0)))
    end
    local card = area.cards[idx0 + 1]
    picked_cards[#picked_cards + 1] = card
  end

  for _, card in ipairs(picked_cards) do
    pcall(function()
      area:add_to_highlighted(card)
      card:juice_up(0.3, 0.3)
    end)
  end

  local anchor = picked_cards[1] or area
  local toast = params.toast_text
  if (toast == nil or toast == "") and #picked_cards > 0 then
    local cname = (picked_cards[1].ability and picked_cards[1].ability.name) or "PICK"
    toast = "AI PICK: " .. tostring(cname)
  end
  if toast and toast ~= "" then
    show_toast(toast, "gold", anchor, 2.2, "near")
  end

  return ok_immediate({
    action_performed = "highlight",
    highlight_intent = intent,
    target_area = target_area,
  })
end

-- Rearrange hand, jokers, or consumables (0-based permutation)
ENDPOINTS.rearrange = function(params)
  params = params or {}
  local ok_r, code_r, msg_r = apply_rearrange(params.target, params.order)
  if not ok_r then
    return err_resp(code_r, msg_r)
  end
  if type(params.toast_text) == "string" and params.toast_text ~= "" then
    show_toast(params.toast_text, "gold", nil, 2.0, "stage")
  end
  return ok_immediate({ action_performed = "rearrange" })
end

-- Play cards (optional atomic `joker_order` / `hand_order` / `toast_text`, plus `cards` or currently highlighted)
ENDPOINTS.play = function(params)
  params = params or {}
  if not G or G.STATE ~= G.STATES.SELECTING_HAND then
    return err_resp("INVALID_STATE", "Not in SELECTING_HAND phase")
  end
  if not state_mod.is_ready_for_input() then
    return err_resp("BUSY", "Game animations are still settling")
  end

  if type(params.joker_order) == "table" then
    local ok_j, code_j, msg_j = apply_rearrange("jokers", params.joker_order)
    if not ok_j then
      return err_resp(code_j, msg_j)
    end
  end

  if type(params.cards) == "table" then
    if #params.cards == 0 then
      return err_resp("BAD_REQUEST", "Must specify at least 1 card to play")
    end
    local ok_setup, code_setup, mapped_or_msg, should_preserve =
      apply_compound_hand_setup(params.cards, params.hand_order, true, true)
    if not ok_setup then
      return err_resp(code_setup, mapped_or_msg)
    end
    local ok, msg = apply_hand_highlight(mapped_or_msg, true, should_preserve)
    if not ok then
      return err_resp("BAD_REQUEST", msg)
    end
  elseif type(params.hand_order) == "table" then
    local ok_h, code_h, msg_h = apply_rearrange("hand", params.hand_order)
    if not ok_h then
      return err_resp(code_h, msg_h)
    end
  end

  if not G.hand.highlighted or #G.hand.highlighted == 0 then
    return err_resp("BAD_REQUEST", "No cards highlighted to play")
  end

  local play_btn = G.buttons and UIBox:get_UIE_by_ID("play_button", G.buttons.UIRoot)
  if not play_btn then
    return err_resp("INTERNAL_ERROR", "Play button UI element not found")
  end

  if type(params.toast_text) == "string" and params.toast_text ~= "" then
    show_toast(params.toast_text, "blue", nil, 2.0, "stage")
  end

  local prev_hands_left = G.GAME.current_round.hands_left
  local auto_cash_out = (params.auto_cash_out == true)
  local cashed_out_triggered = false
  local pre_cash_out_chips = nil
  G.FUNCS.play_cards_from_highlighted(play_btn)

  if params.wait == false then
    return ok_immediate({ action_performed = "play", settled = false })
  end

  return ok_deferred(function()
    if G.STATE == G.STATES.GAME_OVER then
      return true
    end
    if cashed_out_triggered then
      return state_mod.is_ready_for_input() and G.STATE == G.STATES.SHOP and G.shop_jokers ~= nil
    end
    if state_mod.is_round_eval_ready() then
      local is_win_overlay = (G.GAME and G.GAME.won == true and G.OVERLAY_MENU ~= nil)
      if auto_cash_out and not is_win_overlay then
        -- Capture round chips BEFORE cash_out resets round state so Python score audit remains 100% exact!
        pre_cash_out_chips = (G.GAME and G.GAME.chips) or 0
        cashed_out_triggered = true
        G.FUNCS.cash_out({ config = {} })
        return false
      end
      return true
    end
    if not state_mod.is_ready_for_input() then
      return false
    end
    if G.STATE == G.STATES.SELECTING_HAND and G.GAME.current_round.hands_left < prev_hands_left and G.hand and #G.hand.cards > 0 then
      return true
    end
    return false
  end, 24.0, function()
    if cashed_out_triggered then
      return {
        auto_cashed_out = true,
        pre_cash_out_chips_scored = pre_cash_out_chips,
      }
    end
    return nil
  end)
end

-- Discard cards (optional atomic `joker_order` / `hand_order` / `toast_text`)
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

  if type(params.joker_order) == "table" then
    local ok_j, code_j, msg_j = apply_rearrange("jokers", params.joker_order)
    if not ok_j then
      return err_resp(code_j, msg_j)
    end
  end

  if type(params.cards) == "table" then
    if #params.cards == 0 then
      return err_resp("BAD_REQUEST", "Must specify at least 1 card to discard")
    end
    local ok_setup, code_setup, mapped_or_msg, should_preserve =
      apply_compound_hand_setup(params.cards, params.hand_order, true, false)
    if not ok_setup then
      return err_resp(code_setup, mapped_or_msg)
    end
    local ok, msg = apply_hand_highlight(mapped_or_msg, true, should_preserve)
    if not ok then
      return err_resp("BAD_REQUEST", msg)
    end
  elseif type(params.hand_order) == "table" then
    local ok_h, code_h, msg_h = apply_rearrange("hand", params.hand_order)
    if not ok_h then
      return err_resp(code_h, msg_h)
    end
  end

  if not G.hand.highlighted or #G.hand.highlighted == 0 then
    return err_resp("BAD_REQUEST", "No cards highlighted to discard")
  end

  local discard_btn = G.buttons and UIBox:get_UIE_by_ID("discard_button", G.buttons.UIRoot)
  if not discard_btn then
    return err_resp("INTERNAL_ERROR", "Discard button UI element not found")
  end

  if type(params.toast_text) == "string" and params.toast_text ~= "" then
    show_toast(params.toast_text, "red", nil, 2.0, "stage")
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
  if type(params.toast_text) == "string" and params.toast_text ~= "" then
    show_toast(params.toast_text, "gold", nil, 2.0, "stage")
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
  if type(params.toast_text) == "string" and params.toast_text ~= "" then
    show_toast(params.toast_text, "gold", nil, 2.0, "stage")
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

-- Reroll the upcoming Boss Blind using Director's Cut or Retcon voucher ($10)
ENDPOINTS.reroll_boss = function(params)
  params = params or {}
  if not G or G.STATE ~= G.STATES.BLIND_SELECT then
    return err_resp("INVALID_STATE", "Can only reroll Boss Blind during BLIND_SELECT phase")
  end
  if not G.blind_select_opts or not G.blind_select_opts.boss then
    return err_resp("NOT_ALLOWED", "Boss blind pane is not ready")
  end
  local used_v = (G.GAME and G.GAME.used_vouchers) or {}
  local boss_rerolled = (G.GAME and G.GAME.round_resets and G.GAME.round_resets.boss_rerolled == true) or false
  local has_voucher = (used_v["v_retcon"] == true) or (used_v["v_directors_cut"] == true and not boss_rerolled)
  if not has_voucher then
    return err_resp("NOT_ALLOWED", "Requires Retcon or an unused Director's Cut voucher this Ante")
  end
  local max_debt = (G.GAME and G.GAME.bankrupt_at) or 0
  local dollars = (G.GAME and G.GAME.dollars) or 0
  if (dollars - 10) < max_debt then
    return err_resp("NOT_ALLOWED", string.format("Insufficient funds to reroll Boss Blind (cost $10, have $%d)", dollars))
  end

  if type(params.toast_text) == "string" and params.toast_text ~= "" then
    show_toast(params.toast_text, "red", nil, 2.0, "stage")
  end

  G.FUNCS.reroll_boss({})
  if params.wait == false then
    return ok_immediate({ action_performed = "reroll_boss", settled = false })
  end
  return ok_deferred(function()
    local rerolling = G.CONTROLLER and G.CONTROLLER.locks and G.CONTROLLER.locks.boss_reroll
    return (not rerolling)
      and state_mod.is_base_queue_idle()
      and state_mod.is_ready_for_input()
      and G.STATE == G.STATES.BLIND_SELECT
  end, 8.0)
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
  if not state_mod.is_round_eval_ready() then
    return err_resp("BUSY", "Round reward evaluation is still finishing (cash_out_button not ready yet)")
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
  if type(params.toast_text) == "string" and params.toast_text ~= "" then
    show_toast(params.toast_text, "green", nil, 2.0, "stage")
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
    if type(params.toast_text) == "string" and params.toast_text ~= "" then
      show_toast(params.toast_text, "gold", nil, 2.0, "stage")
    end
    G.FUNCS.use_card(mock_btn)
  else
    local btn_id = (params.buy_and_use == true) and "buy_and_use" or nil
    if btn_id == "buy_and_use" and card.ability and card.ability.consumeable then
      if type(card.can_use_consumeable) == "function" and not card:can_use_consumeable() then
        return err_resp("NOT_ALLOWED", "This consumable cannot be used directly from the Shop (requires hand card targets)")
      end
    end
    if type(params.toast_text) == "string" and params.toast_text ~= "" then
      show_toast(params.toast_text, "gold", nil, 2.0, "stage")
    end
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
  if type(params.toast_text) == "string" and params.toast_text ~= "" then
    show_toast(params.toast_text, "red", nil, 2.0, "stage")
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

-- Use a held consumable (`index`: 0-based, optional `hand_cards` / `joker_order` / `hand_order` / `toast_text`)
ENDPOINTS.use_consumable = function(params)
  params = params or {}
  local idx0 = params.index
  if type(idx0) ~= "number" or not G.consumeables or not G.consumeables.cards or not G.consumeables.cards[idx0 + 1] then
    return err_resp("BAD_REQUEST", "Invalid consumable `index`")
  end
  if type(params.joker_order) == "table" then
    local ok_j, code_j, msg_j = apply_rearrange("jokers", params.joker_order)
    if not ok_j then
      return err_resp(code_j, msg_j)
    end
  end
  if type(params.hand_cards) == "table" then
    local ok_setup, code_setup, mapped_or_msg, should_preserve =
      apply_compound_hand_setup(params.hand_cards, params.hand_order, true, true)
    if not ok_setup then
      return err_resp(code_setup, mapped_or_msg)
    end
    local ok, msg = apply_hand_highlight(mapped_or_msg, true, should_preserve)
    if not ok then
      return err_resp("BAD_REQUEST", msg)
    end
  elseif type(params.hand_order) == "table" then
    local ok_h, code_h, msg_h = apply_rearrange("hand", params.hand_order)
    if not ok_h then
      return err_resp(code_h, msg_h)
    end
  end
  local card = G.consumeables.cards[idx0 + 1]
  if not card:can_use_consumeable() then
    return err_resp("NOT_ALLOWED", "Consumable cannot be used right now (check target card selection requirements)")
  end
  if type(params.toast_text) == "string" and params.toast_text ~= "" then
    show_toast(params.toast_text, "purple", nil, 2.0, "stage")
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

  if type(params.toast_text) == "string" and params.toast_text ~= "" then
    show_toast(params.toast_text, "gold", nil, 2.0, "stage")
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
