-- Entrypoint for auto-balatro-bridge (Pure Lovely Mod, MIT License)
-- Preserves 100% of the player's vanilla Balatro audio, CRT shaders, VSync, and game speed!

local server = require("auto_balatro.server")

local M = {
  initialized = false,
}

function M.init()
  if M.initialized then
    return
  end
  M.initialized = true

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
