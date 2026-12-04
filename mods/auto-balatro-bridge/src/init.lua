-- Entrypoint for auto-balatro-bridge (Pure Lovely Mod, MIT License)
-- Preserves 100% of the player's vanilla Balatro audio, CRT shaders, VSync, and game speed,
-- and guards against vanilla Balatro's nil `MONITOR_DIMS` crash on macOS virtual displays.

local server = require("auto_balatro.server")

local M = {
  initialized = false,
  display_guard_installed = false,
}

function M.install_display_guard()
  if M.display_guard_installed then
    return
  end
  M.display_guard_installed = true

  -- Vanilla Balatro (`functions/misc_functions.lua:32,55`) indexes `love.window.getFullscreenModes(i)[1]`
  -- without nil-checking. On macOS virtual displays (e.g. remote desktop / headless Mac Mini),
  -- SDL2 returns an empty table `{}`, crashing when opening Settings -> Video!
  if love and love.window and type(love.window.getFullscreenModes) == "function" then
    local orig_get_modes = love.window.getFullscreenModes
    love.window.getFullscreenModes = function(display)
      local ok, modes = pcall(orig_get_modes, display)
      if ok and type(modes) == "table" and #modes > 0 then
        return modes
      end

      local dw, dh = 1920, 1080
      if type(love.window.getDesktopDimensions) == "function" then
        local ok_d, rw, rh = pcall(love.window.getDesktopDimensions, display or 1)
        if ok_d and type(rw) == "number" and rw > 0 and type(rh) == "number" and rh > 0 then
          dw, dh = rw, rh
        end
      end

      local fallback = { { width = dw, height = dh } }
      for _, preset in ipairs({ { 1920, 1080 }, { 1600, 900 }, { 1440, 900 }, { 1280, 720 } }) do
        if preset[1] <= dw and preset[2] <= dh and not (preset[1] == dw and preset[2] == dh) then
          fallback[#fallback + 1] = { width = preset[1], height = preset[2] }
        end
      end
      return fallback
    end
  end

  if type(_G.GET_DISPLAYINFO) == "function" then
    local orig_gdi = _G.GET_DISPLAYINFO
    _G.GET_DISPLAYINFO = function(screenmode, display)
      if G and G.SETTINGS and G.SETTINGS.WINDOW and love and love.window then
        local cnt = math.max(1, love.window.getDisplayCount() or 1)
        if (G.SETTINGS.WINDOW.selected_display or 1) > cnt then
          G.SETTINGS.WINDOW.selected_display = 1
        end
        if display and display > cnt then
          display = 1
        end
      end
      return orig_gdi(screenmode, display)
    end
  end
end

function M.init()
  if M.initialized then
    return
  end
  M.initialized = true
  M.install_display_guard()

  local host = os.getenv("AUTO_BALATRO_HOST") or "127.0.0.1"
  local port = tonumber(os.getenv("AUTO_BALATRO_PORT")) or 12346
  server.start(host, port)
end

function M.update(dt)
  if not M.initialized then
    M.init()
  end
  server.update(dt)
end

return M
