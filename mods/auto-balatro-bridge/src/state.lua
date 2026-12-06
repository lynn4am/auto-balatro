-- Structured game state extractor for auto-balatro (MIT License)
-- Works in pure Lovely (vanilla Balatro) and coexists cleanly with Steamodded.

local json = require("auto_balatro.json")

local M = {
  BRIDGE_SCHEMA_VERSION = 5,
  live_fps = nil,
}

local PACK_STATE_NAMES = {
  TAROT_PACK = true,
  PLANET_PACK = true,
  SPECTRAL_PACK = true,
  STANDARD_PACK = true,
  BUFFOON_PACK = true,
  SMODS_BOOSTER_OPENED = true,
}

function M.get_state_name(state_num)
  if not G or not G.STATES then
    return "UNKNOWN"
  end
  for name, val in pairs(G.STATES) do
    if val == state_num then
      return name
    end
  end
  return "UNKNOWN"
end

function M.is_pack_state(state_num)
  local name = M.get_state_name(state_num)
  return PACK_STATE_NAMES[name] == true
end

local SUIT_SHORT = {
  Hearts = "H",
  Diamonds = "D",
  Clubs = "C",
  Spades = "S",
}

local RANK_SHORT = {
  ["2"] = "2",
  ["3"] = "3",
  ["4"] = "4",
  ["5"] = "5",
  ["6"] = "6",
  ["7"] = "7",
  ["8"] = "8",
  ["9"] = "9",
  ["10"] = "T",
  ["Jack"] = "J",
  ["Queen"] = "Q",
  ["King"] = "K",
  ["Ace"] = "A",
}

-- Recursively clean up DynaText / Moveable objects created by generate_UIBox_ability_table
local function cleanup_ui_nodes(nodes, visited)
  if type(nodes) ~= "table" then
    return
  end
  visited = visited or {}
  if visited[nodes] then
    return
  end
  visited[nodes] = true

  local cfg = nodes.config
  if type(cfg) == "table" and cfg.object then
    local obj = cfg.object
    if type(obj) == "table" and type(obj.remove) == "function" then
      pcall(function()
        obj:remove()
      end)
    end
    cfg.object = nil
  end

  if type(nodes.nodes) == "table" then
    cleanup_ui_nodes(nodes.nodes, visited)
  end
  if type(nodes.children) == "table" then
    cleanup_ui_nodes(nodes.children, visited)
  end
  for k, v in pairs(nodes) do
    if k ~= "nodes" and k ~= "children" and k ~= "config" and type(v) == "table" then
      cleanup_ui_nodes(v, visited)
    end
  end
end

local function extract_text_from_ui_section(section_rows)
  if type(section_rows) ~= "table" then
    return ""
  end
  local lines = {}
  for _, row in ipairs(section_rows) do
    if type(row) == "table" then
      local parts = {}
      for _, node in ipairs(row) do
        if type(node) == "table" then
          if node.config and type(node.config.text) == "string" then
            parts[#parts + 1] = node.config.text
          elseif type(node.nodes) == "table" then
            for _, sub in ipairs(node.nodes) do
              if type(sub) == "table" and sub.config and type(sub.config.text) == "string" then
                parts[#parts + 1] = sub.config.text
              end
            end
          end
        end
      end
      if #parts > 0 then
        lines[#lines + 1] = table.concat(parts, "")
      end
    end
  end
  return table.concat(lines, " ")
end

local function get_card_ui_info(card)
  local ok, ui_table = pcall(function()
    return card:generate_UIBox_ability_table()
  end)
  if not ok or type(ui_table) ~= "table" then
    return nil, ""
  end

  local title = nil
  if type(ui_table.name) == "table" then
    title = extract_text_from_ui_section({ ui_table.name })
    if title == "" then
      title = extract_text_from_ui_section(ui_table.name)
    end
  elseif type(ui_table.name) == "string" then
    title = ui_table.name
  end

  local desc = extract_text_from_ui_section(ui_table.main)

  cleanup_ui_nodes(ui_table.main)
  cleanup_ui_nodes(ui_table.info)
  if type(ui_table.name) == "table" then
    cleanup_ui_nodes(ui_table.name)
  end

  return title, desc
end

-- Sanitize scalar/shallow table values from card.ability so Python gets live dynamic counters
local function sanitize_ability(ab)
  if type(ab) ~= "table" then
    return {}
  end
  local out = {}
  local scalar_keys = {
    "name",
    "effect",
    "set",
    "mult",
    "h_mult",
    "t_mult",
    "x_mult",
    "h_x_mult",
    "t_chips",
    "bonus",
    "perma_bonus",
    "h_dollars",
    "p_dollars",
    "h_size",
    "d_size",
    "hands_played_at_create",
    "steel_tally",
    "caino_xmult",
    "yorick_discards",
    "invis_rounds",
    "burnt_hand",
    "loyalty_remaining",
    "driver_tally",
    "stone_tally",
    "consumeable_tally",
  }
  for _, k in ipairs(scalar_keys) do
    local v = ab[k]
    local vt = type(v)
    if vt == "number" or vt == "string" or vt == "boolean" then
      out[k] = v
    end
  end

  local ex = ab.extra
  local ext = type(ex)
  if ext == "number" or ext == "string" or ext == "boolean" then
    out.extra = ex
  elseif ext == "table" then
    local clean_ex = {}
    for k, v in pairs(ex) do
      local kt = type(k)
      local vt = type(v)
      if (kt == "string" or kt == "number") and (vt == "number" or vt == "string" or vt == "boolean") then
        clean_ex[tostring(k)] = v
      end
    end
    out.extra = clean_ex
  end

  return out
end

local function extract_edition(ed)
  if type(ed) ~= "table" then
    return nil
  end
  if ed.polychrome then
    return "polychrome"
  elseif ed.holo then
    return "holo"
  elseif ed.foil then
    return "foil"
  elseif ed.negative then
    return "negative"
  elseif type(ed.type) == "string" then
    return string.lower(ed.type)
  end
  return nil
end

local function extract_card(card, index0, include_hidden, mask_hidden)
  local is_hidden = (card.facing == "back")
  local should_mask = is_hidden and mask_hidden and not include_hidden

  local center = card.config and card.config.center or {}
  local key = (card.config and card.config.center_key) or center.key or ""
  local card_key = (card.config and card.config.card_key) or nil
  local ab = card.ability or {}
  local base = card.base or {}

  local ui_title, effect_text = nil, ""
  local is_playing_card = (ab.set == "Default" or ab.set == "Enhanced")
  if not should_mask and not is_playing_card then
    ui_title, effect_text = get_card_ui_info(card)
  end

  local suit_full = base.suit or (card.config and card.config.card and card.config.card.suit) or nil
  local rank_full = base.value or (card.config and card.config.card and card.config.card.value) or nil

  local enhancement = nil
  if key ~= "" and key ~= "c_base" and (ab.set == "Enhanced" or string.sub(key, 1, 2) == "m_") then
    enhancement = key
  end

  local obj = {
    index = index0,
    id = card.sort_id or 0,
    set = ab.set or "Default",
    hidden = should_mask,
    debuff = (card.debuff == true),
    highlighted = (card.highlighted == true),
    forced_selection = (ab.forced_selection == true),
    cost = card.cost or 0,
    sell_cost = card.sell_cost or 0,
    eternal = (ab.eternal == true),
    perishable = (ab.perishable == true),
    perish_tally = ab.perish_tally or nil,
    rental = (ab.rental == true),
  }

  if should_mask then
    obj.key = "hidden"
    obj.name = "Face-down Card"
    obj.internal_name = "Face-down Card"
    obj.effect_text = "Face-down (hidden)"
    obj.ability = {}
  else
    obj.key = key
    obj.card_key = card_key
    obj.name = (ui_title and ui_title ~= "" and ui_title) or ab.name or center.name or key
    obj.internal_name = ab.name or center.name or key
    obj.suit = suit_full and SUIT_SHORT[suit_full] or nil
    obj.suit_name = suit_full
    obj.rank = rank_full and RANK_SHORT[rank_full] or nil
    obj.rank_name = rank_full
    obj.rank_id = base.id or nil
    obj.nominal = base.nominal or nil
    obj.enhancement = enhancement
    obj.edition = extract_edition(card.edition)
    obj.seal = card.seal or nil
    obj.rarity = center.rarity or nil
    obj.blueprint_compat = (center.blueprint_compat ~= false)
    obj.ability = sanitize_ability(ab)
    obj.effect_text = effect_text
  end

  return obj
end

local function extract_area(area, include_hidden, mask_hidden)
  if not area or type(area.cards) ~= "table" then
    return {
      count = 0,
      limit = (area and area.config and area.config.card_limit) or 0,
      highlighted_limit = (area and area.config and area.config.highlighted_limit) or 0,
      cards = json.array({}),
    }
  end
  local cards = {}
  for i, c in ipairs(area.cards) do
    cards[i] = extract_card(c, i - 1, include_hidden, mask_hidden)
  end
  return {
    count = #cards,
    limit = (area.config and area.config.card_limit) or 0,
    highlighted_limit = (area.config and area.config.highlighted_limit) or 0,
    sort_mode = (area.config and area.config.sort) or nil,
    cards = json.array(cards),
  }
end

local function extract_blind_effect(blind_proto)
  if not blind_proto or not G.localization or not G.localization.descriptions or not G.localization.descriptions.Blind then
    return ""
  end
  local loc = G.localization.descriptions.Blind[blind_proto.key]
  if loc and type(loc.text) == "table" then
    local joined = table.concat(loc.text, " ")
    -- Strip Balatro formatting markers like {C:attention} or #1#
    joined = joined:gsub("{[^}]*}", "")
    return joined
  end
  return ""
end

local function extract_blinds()
  local out = {}
  if not G or not G.GAME then
    return out
  end

  -- Active / current blind object
  if G.GAME.blind and G.GAME.blind.name and G.GAME.blind.name ~= "" then
    local b = G.GAME.blind
    local b_key = (b.config and b.config.blind and b.config.blind.key) or ""
    local proto = (b_key ~= "" and G.P_BLINDS and G.P_BLINDS[b_key]) or nil
    out.active = {
      key = b_key,
      name = b.loc_name or b.name or "",
      internal_name = b.name or "",
      chips_target = b.chips or 0,
      mult = b.mult or 1,
      boss = (b.boss == true),
      disabled = (b.disabled == true),
      triggered = (b.triggered == true),
      hands_sub = b.hands_sub or 0,
      discards_sub = b.discards_sub or 0,
      effect_text = proto and extract_blind_effect(proto) or "",
    }
  end

  local rr = G.GAME.round_resets
  if rr and rr.blind_choices then
    local ante = math.max(1, rr.blind_ante or rr.ante or 1)
    local scaling = G.GAME.starting_params and G.GAME.starting_params.ante_scaling or 1
    local base_amt = 300
    if type(get_blind_amount) == "function" then
      local ok, amt = pcall(get_blind_amount, ante)
      if ok and type(amt) == "number" then
        base_amt = amt
      end
    end

    out.choices = {}
    for _, slot in ipairs({ "Small", "Big", "Boss" }) do
      local b_key = rr.blind_choices[slot]
      local proto = (b_key and G.P_BLINDS and G.P_BLINDS[b_key]) or nil
      local status = (rr.blind_states and rr.blind_states[slot]) or "Unknown"
      local tag_key = (rr.blind_tags and rr.blind_tags[slot]) or nil
      local tag_name = nil
      if tag_key and G.localization and G.localization.descriptions and G.localization.descriptions.Tag and G.localization.descriptions.Tag[tag_key] then
        tag_name = G.localization.descriptions.Tag[tag_key].name
      end
      local mult = (proto and proto.mult) or (slot == "Small" and 1 or (slot == "Big" and 1.5 or 2))
      out.choices[string.lower(slot)] = {
        key = b_key or "",
        name = (proto and proto.name) or (slot .. " Blind"),
        status = status,
        chips_target = math.floor(base_amt * mult * scaling),
        tag_key = tag_key,
        tag_name = tag_name,
        effect_text = proto and extract_blind_effect(proto) or "",
      }
    end
    out.blind_on_deck = G.GAME.blind_on_deck or nil
  end

  local boss_rerolled = (rr and rr.boss_rerolled == true) or false
  local can_reroll_boss = false
  if G.STATE == G.STATES.BLIND_SELECT and G.GAME.used_vouchers then
    local afford = ((G.GAME.dollars or 0) - (G.GAME.bankrupt_at or 0)) >= 10
    local has_voucher = (G.GAME.used_vouchers["v_retcon"] == true)
      or (G.GAME.used_vouchers["v_directors_cut"] == true and not boss_rerolled)
    can_reroll_boss = afford and has_voucher
  end
  out.boss_rerolled = boss_rerolled
  out.can_reroll_boss = can_reroll_boss

  return out
end

function M.is_base_queue_idle()
  if not G or not G.E_MANAGER or not G.E_MANAGER.queues or not G.E_MANAGER.queues.base then
    return true
  end
  for _, ev in ipairs(G.E_MANAGER.queues.base) do
    if ev and ev.blocking ~= false and not ev.complete then
      return false
    end
  end
  return true
end

function M.is_round_eval_ready()
  if not G or G.STATE ~= G.STATES.ROUND_EVAL then
    return false
  end
  -- Allow `continue_endless` immediately when Ante 8 victory overlay is active
  if G.GAME and G.GAME.won == true and G.OVERLAY_MENU ~= nil then
    return (G.screenwipe == nil)
  end
  -- Ready as soon as G.round_eval is mounted and blocking base-queue reward events finish
  -- (guarantees `G.GAME.current_round.dollars` is populated and `cash_out_button` is ready!).
  return G.round_eval ~= nil
    and G.STATE_COMPLETE == true
    and G.screenwipe == nil
    and M.is_base_queue_idle()
end

function M.is_ready_for_input()
  if not G then
    return false
  end
  if G.STATE == G.STATES.GAME_OVER or G.STATE == G.STATES.MENU then
    return (G.screenwipe == nil)
  end
  if G.STATE == G.STATES.ROUND_EVAL then
    return M.is_round_eval_ready()
  end
  -- Allow `continue_endless` if victory overlay is active in any state
  if G.GAME and G.GAME.won == true and G.OVERLAY_MENU ~= nil then
    return (G.screenwipe == nil)
  end
  if G.CONTROLLER and (G.CONTROLLER.locked == true or (G.CONTROLLER.locks and G.CONTROLLER.locks.frame == true)) then
    return false
  end
  if G.GAME and G.GAME.STOP_USE and G.GAME.STOP_USE > 0 then
    return false
  end
  if not G.STATE_COMPLETE then
    return false
  end
  return true
end

function M.get_gamestate(opts)
  opts = opts or {}
  local include_hidden = (opts.include_hidden == true)

  if not G then
    return {
      phase = "BOOTING",
      ready_for_input = false,
    }
  end

  local phase_name = M.get_state_name(G.STATE)
  local win_screen_active = (G.GAME and G.GAME.won == true and G.OVERLAY_MENU ~= nil and G.STATE == G.STATES.ROUND_EVAL) or false
  local res = {
    bridge_schema_version = M.BRIDGE_SCHEMA_VERSION,
    fps = M.live_fps,
    phase = phase_name,
    stage = (G.STAGE == G.STAGES.RUN and "RUN") or (G.STAGE == G.STAGES.MAIN_MENU and "MAIN_MENU") or "OTHER",
    is_pack_phase = M.is_pack_state(G.STATE),
    win_screen_active = win_screen_active,
    overlay_active = (G.OVERLAY_MENU ~= nil),
    ready_for_input = M.is_ready_for_input(),
  }

  if G.STAGE ~= G.STAGES.RUN or not G.GAME then
    return res
  end

  local gm = G.GAME
  local cr = gm.current_round or {}
  local back_center = gm.selected_back and gm.selected_back.effect and gm.selected_back.effect.center or nil

  -- Used vouchers
  local vouchers = {}
  if type(gm.used_vouchers) == "table" then
    for k, v in pairs(gm.used_vouchers) do
      if v then
        vouchers[#vouchers + 1] = tostring(k)
      end
    end
    table.sort(vouchers)
  end

  -- Consumable usage totals (for Fortune Teller / Constellation / Satellite etc.)
  local usage = {}
  if type(gm.consumeable_usage_total) == "table" then
    for k, v in pairs(gm.consumeable_usage_total) do
      if type(v) == "number" then
        usage[tostring(k)] = v
      end
    end
  end

  -- Last Tarot/Planet used (for The Fool memory)
  local last_tp_key = gm.last_tarot_planet
  local last_tp_name = nil
  if last_tp_key and G.P_CENTERS and G.P_CENTERS[last_tp_key] then
    local proto = G.P_CENTERS[last_tp_key]
    last_tp_name = proto.name
    if type(localize) == "function" and proto.set then
      local ok_loc, loc_name = pcall(localize, { type = "name_text", key = proto.key, set = proto.set })
      if ok_loc and type(loc_name) == "string" and loc_name ~= "" then
        last_tp_name = loc_name
      end
    end
  end

  -- Active (unspent) Skip / Diet Cola Tags
  local active_tags = {}
  if type(gm.tags) == "table" then
    for _, t in ipairs(gm.tags) do
      if type(t) == "table" and not t.triggered then
        local tkey = t.key or ""
        local tname = t.name or tkey
        if tkey ~= "" and G.localization and G.localization.descriptions and G.localization.descriptions.Tag and G.localization.descriptions.Tag[tkey] then
          tname = G.localization.descriptions.Tag[tkey].name or tname
        end
        local entry = {
          key = tkey,
          name = tname,
        }
        if tkey == "tag_orbital" and t.ability and type(t.ability.orbital_hand) == "string" then
          entry.orbital_hand = t.ability.orbital_hand
        end
        active_tags[#active_tags + 1] = entry
      end
    end
  end

  res.run = {
    ante = (gm.round_resets and gm.round_resets.ante) or 0,
    round = gm.round or 0,
    dollars = gm.dollars or 0,
    bankrupt_at = gm.bankrupt_at or 0,
    interest_cap = gm.interest_cap or 25,
    interest_amount = gm.interest_amount or 1,
    inflation = gm.inflation or 0,
    discount_percent = gm.discount_percent or 0,
    deck_key = (back_center and back_center.key) or "",
    deck_name = (gm.selected_back and gm.selected_back.name) or "",
    stake = gm.stake or 1,
    won = (gm.won == true),
    hands_played_total = gm.hands_played or 0,
    unused_discards = gm.unused_discards or 0,
    skips = gm.skips or 0,
    probabilities_normal = (gm.probabilities and gm.probabilities.normal) or 1,
    starting_deck_size = (gm.starting_deck_size) or 52,
    last_tarot_planet_key = last_tp_key,
    last_tarot_planet_name = last_tp_name,
    used_vouchers = json.array(vouchers),
    active_tags = json.array(active_tags),
    consumeable_usage_total = usage,
  }

  if include_hidden and gm.pseudorandom and gm.pseudorandom.seed then
    res.run.seed = gm.pseudorandom.seed
  end

  -- Round dynamic trackers (Idol, Ancient, Castle, Mail-In Rebate, Eye, Mouth)
  res.current_round = {
    hands_left = cr.hands_left or 0,
    hands_played = cr.hands_played or 0,
    discards_left = cr.discards_left or 0,
    discards_used = cr.discards_used or 0,
    chips_scored = gm.chips or 0,
    reroll_cost = cr.reroll_cost or 0,
    free_rerolls = cr.free_rerolls or 0,
    only_hand = cr.only_hand or nil,
    most_played_poker_hand = cr.most_played_poker_hand or nil,
    ancient_suit = (cr.ancient_card and cr.ancient_card.suit and SUIT_SHORT[cr.ancient_card.suit]) or nil,
    castle_suit = (cr.castle_card and cr.castle_card.suit and SUIT_SHORT[cr.castle_card.suit]) or nil,
    idol_card = (cr.idol_card and {
      suit = cr.idol_card.suit and SUIT_SHORT[cr.idol_card.suit] or nil,
      rank = cr.idol_card.value and RANK_SHORT[cr.idol_card.value] or nil,
    }) or nil,
    mail_rank = (cr.mail_card and cr.mail_card.value and RANK_SHORT[cr.mail_card.value]) or nil,
  }

  -- Poker hand levels
  local hands_out = {}
  if type(gm.hands) == "table" then
    for hname, hdata in pairs(gm.hands) do
      if type(hdata) == "table" then
        hands_out[hname] = {
          visible = (hdata.visible ~= false),
          level = hdata.level or 1,
          chips = hdata.chips or 0,
          mult = hdata.mult or 0,
          s_chips = hdata.s_chips or 0,
          s_mult = hdata.s_mult or 0,
          l_chips = hdata.l_chips or 0,
          l_mult = hdata.l_mult or 0,
          played = hdata.played or 0,
          played_this_round = hdata.played_this_round or 0,
        }
      end
    end
  end
  res.poker_hands = hands_out

  -- Blinds
  res.blinds = extract_blinds()

  -- Card areas
  res.hand = extract_area(G.hand, include_hidden, true)
  res.jokers = extract_area(G.jokers, include_hidden, true)
  res.consumables = extract_area(G.consumeables, include_hidden, false)

  -- Remaining deck: sort canonically when not include_hidden so draw order is never leaked!
  -- Matches vanilla `UI_definitions.lua:3264`: when `not include_hidden`, any face-down (`facing == "back"`)
  -- cards in `G.hand` are merged into the sorted unseen card pool while preserving `count = #G.deck.cards`
  -- (keeps Blue Joker chip math exact AND eliminates deck-subtraction side-channel leaks!).
  if G.deck and type(G.deck.cards) == "table" then
    local true_deck_count = #G.deck.cards
    local deck_cards = {}
    for i, c in ipairs(G.deck.cards) do
      -- Deck cards sit face-down in G.deck physically, so mask_hidden=false because viewing remaining deck is public in Balatro UI!
      deck_cards[i] = extract_card(c, i - 1, true, false)
    end
    local hidden_hand_merged = 0
    if not include_hidden and G.hand and type(G.hand.cards) == "table" then
      for _, hc in ipairs(G.hand.cards) do
        if hc.facing == "back" then
          hidden_hand_merged = hidden_hand_merged + 1
          deck_cards[#deck_cards + 1] = extract_card(hc, #deck_cards, true, false)
        end
      end
    end
    if not include_hidden then
      table.sort(deck_cards, function(a, b)
        local sa, sb = a.suit or "", b.suit or ""
        if sa ~= sb then
          return sa < sb
        end
        local ra, rb = a.rank_id or 0, b.rank_id or 0
        if ra ~= rb then
          return ra < rb
        end
        return (a.id or 0) < (b.id or 0)
      end)
      for i, dc in ipairs(deck_cards) do
        dc.index = i - 1
      end
    end
    res.deck_remaining = {
      count = true_deck_count,
      includes_hidden_hand_cards = hidden_hand_merged,
      cards = json.array(deck_cards),
    }
  else
    res.deck_remaining = { count = 0, includes_hidden_hand_cards = 0, cards = json.array({}) }
  end

  res.discard_count = (G.discard and G.discard.cards and #G.discard.cards) or 0
  res.playing_cards_total = (G.playing_cards and #G.playing_cards) or 0

  -- Full deck summary from G.playing_cards (strictly unordered public aggregate: survives SHOP/PACK/BLIND_SELECT)
  if type(G.playing_cards) == "table" then
    local suit_counts = { H = 0, D = 0, C = 0, S = 0 }
    local rank_counts = {}
    local enh_counts = {}
    local seal_counts = {}
    local ed_counts = {}
    local special_cards = {}
    for _, pc in ipairs(G.playing_cards) do
      local base = pc.base or {}
      local ab = pc.ability or {}
      local key = (pc.config and pc.config.center_key) or ""
      local s_short = base.suit and SUIT_SHORT[base.suit] or nil
      local r_short = base.value and RANK_SHORT[base.value] or nil
      local is_stone = (key == "m_stone" or ab.effect == "Stone Card")
      if not is_stone then
        if s_short and suit_counts[s_short] ~= nil then
          suit_counts[s_short] = suit_counts[s_short] + 1
        end
        if r_short then
          rank_counts[r_short] = (rank_counts[r_short] or 0) + 1
        end
      end
      local enh = nil
      if key ~= "" and key ~= "c_base" and (ab.set == "Enhanced" or string.sub(key, 1, 2) == "m_") then
        enh = key
        enh_counts[enh] = (enh_counts[enh] or 0) + 1
      end
      local ed = extract_edition(pc.edition)
      if ed then
        ed_counts[ed] = (ed_counts[ed] or 0) + 1
      end
      if pc.seal then
        seal_counts[pc.seal] = (seal_counts[pc.seal] or 0) + 1
      end
      if enh or ed or pc.seal then
        special_cards[#special_cards + 1] = {
          rank = is_stone and "Stone" or (r_short or "?"),
          suit = is_stone and "" or (s_short or ""),
          rank_id = is_stone and 0 or (base.id or 0),
          enhancement = enh,
          edition = ed,
          seal = pc.seal or nil,
        }
      end
    end
    table.sort(special_cards, function(a, b)
      if a.suit ~= b.suit then
        return a.suit < b.suit
      end
      if a.rank_id ~= b.rank_id then
        return a.rank_id > b.rank_id
      end
      return (a.enhancement or "") < (b.enhancement or "")
    end)
    res.full_deck_summary = {
      total_cards = #G.playing_cards,
      suit_counts = suit_counts,
      rank_counts = rank_counts,
      enhancement_counts = enh_counts,
      seal_counts = seal_counts,
      edition_counts = ed_counts,
      special_cards = json.array(special_cards),
    }
  end

  -- Shop & Booster Packs
  if G.STATE == G.STATES.SHOP or (G.shop_jokers and G.shop_jokers.cards and #G.shop_jokers.cards > 0) then
    res.shop = {
      jokers = extract_area(G.shop_jokers, include_hidden, false),
      vouchers = extract_area(G.shop_vouchers, include_hidden, false),
      boosters = extract_area(G.shop_booster, include_hidden, false),
    }
  end

  if G.pack_cards and not G.pack_cards.REMOVED and type(G.pack_cards.cards) == "table" then
    res.pack = {
      choices_remaining = gm.pack_choices or 0,
      cards = extract_area(G.pack_cards, include_hidden, true).cards,
      count = #G.pack_cards.cards,
    }
  end

  return res
end

return M
