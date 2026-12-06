-- Non-blocking HTTP/1.1 JSON-RPC 2.0 server inside love.update(dt) (MIT License)
-- Zero frame freezes; supports deferred settlement checks while Balatro renders smooth 60fps animations.

local socket = require("socket")
local json = require("auto_balatro.json")
local state_mod = require("auto_balatro.state")
local actions_mod = require("auto_balatro.actions")

local M = {
  host = "127.0.0.1",
  port = 12346,
  server_sock = nil,
  clients = {},
  pending_job = nil,
  fps_ema = 60.0,
  last_wall_time = nil,
}

local ERROR_CODES = {
  PARSE_ERROR = -32700,
  INVALID_REQUEST = -32600,
  METHOD_NOT_FOUND = -32601,
  BAD_REQUEST = -32602,
  INTERNAL_ERROR = -32603,
  INVALID_STATE = -32001,
  NOT_ALLOWED = -32002,
  BUSY = -32003,
  TIMEOUT = -32004,
}

local MAX_BODY_SIZE = 262144 -- 256KB max request payload

local function send_all(sock, data)
  local total = #data
  local idx = 1
  while idx <= total do
    local sent, err, last_sent = sock:send(data, idx)
    if sent then
      idx = sent + 1
    elseif last_sent and last_sent >= idx then
      idx = last_sent + 1
    else
      return false, err
    end
  end
  return true, nil
end

local function send_http_json(client_sock, status_code, status_text, payload_tbl)
  local body = json.encode(payload_tbl)
  local resp = table.concat({
    string.format("HTTP/1.1 %d %s", status_code, status_text),
    "Content-Type: application/json; charset=utf-8",
    "Access-Control-Allow-Origin: *",
    "Content-Length: " .. tostring(#body),
    "Connection: close",
    "",
    body,
  }, "\r\n")
  pcall(function()
    client_sock:settimeout(0.5)
    send_all(client_sock, resp)
    client_sock:close()
  end)
end

local function send_rpc_result(client_sock, req_id, result_tbl)
  send_http_json(client_sock, 200, "OK", {
    jsonrpc = "2.0",
    id = req_id,
    result = result_tbl,
  })
end

local function send_rpc_error(client_sock, req_id, code_name, message)
  send_http_json(client_sock, 200, "OK", {
    jsonrpc = "2.0",
    id = req_id,
    error = {
      code = ERROR_CODES[code_name] or -32000,
      message = message or code_name,
      data = { name = code_name },
    },
  })
end

function M.start(host, port)
  M.host = host or M.host
  M.port = port or M.port

  local srv, err = socket.tcp()
  if not srv then
    print("[auto-balatro] Failed to create TCP socket: " .. tostring(err))
    return false
  end

  srv:setoption("reuseaddr", true)
  local ok_bind, bind_err = srv:bind(M.host, M.port)
  if not ok_bind then
    print(string.format("[auto-balatro] Failed to bind %s:%d -> %s", M.host, M.port, tostring(bind_err)))
    srv:close()
    return false
  end

  local ok_listen, listen_err = srv:listen(8)
  if not ok_listen then
    print("[auto-balatro] Failed to listen: " .. tostring(listen_err))
    srv:close()
    return false
  end

  srv:settimeout(0)
  M.server_sock = srv
  print(string.format("[auto-balatro] Co-pilot JSON-RPC server listening on http://%s:%d", M.host, M.port))
  return true
end

local function handle_jsonrpc_body(client_sock, raw_body)
  local ok_dec, req = pcall(json.decode, raw_body)
  if not ok_dec or type(req) ~= "table" then
    send_rpc_error(client_sock, nil, "PARSE_ERROR", "Invalid JSON payload")
    return
  end

  local req_id = req.id
  local method = req.method
  local params = req.params or {}

  if type(method) ~= "string" then
    send_rpc_error(client_sock, req_id, "INVALID_REQUEST", "Missing string `method`")
    return
  end

  -- Allow read-only calls (`health`, `get_state`) even while a deferred action is settling!
  if M.pending_job and method ~= "health" and method ~= "get_state" then
    send_rpc_error(client_sock, req_id, "BUSY", "Another gameplay action is still settling")
    return
  end

  local out = actions_mod.dispatch(method, params)
  if not out.ok then
    send_rpc_error(client_sock, req_id, out.error_code or "INTERNAL_ERROR", out.message)
    return
  end

  if out.deferred then
    local req_timeout = out.timeout or 10.0
    M.pending_job = {
      sock = client_sock,
      req_id = req_id,
      method = method,
      check = out.check,
      extra_fn = out.extra_fn,
      elapsed = 0,
      started_at = socket.gettime(),
      min_delay = 0.08, -- wait at least ~5 frames so event queue starts
      timeout = req_timeout,
      -- Strictly below Python HTTP timeout (32s) so macOS App Nap / low-FPS never triggers hard socket ReadTimeout!
      wall_timeout = math.min(req_timeout, 24.0),
    }
    return
  end

  send_rpc_result(client_sock, req_id, out.result)
end

local function step_client(c, dt)
  c.age = c.age + dt
  if c.age > 5.0 then
    pcall(function()
      c.sock:close()
    end)
    return true -- remove
  end

  local chunk, err, partial = c.sock:receive(8192)
  local data = chunk or partial
  if data and #data > 0 then
    c.buf = c.buf .. data
  end

  if not c.headers_parsed then
    local hdr_end = c.buf:find("\r\n\r\n", 1, true)
    if hdr_end then
      local hdr_block = c.buf:sub(1, hdr_end - 1)
      c.body_buf = c.buf:sub(hdr_end + 4)
      local first_line = hdr_block:match("^([^\r\n]+)") or ""
      local http_method = first_line:match("^(%u+)%s+")
      if http_method == "OPTIONS" then
        send_http_json(c.sock, 200, "OK", { ok = true })
        return true
      elseif http_method == "GET" then
        send_http_json(c.sock, 200, "OK", {
          service = "auto-balatro-bridge",
          version = "0.4.1",
          bridge_schema_version = state_mod.BRIDGE_SCHEMA_VERSION,
          fps = state_mod.live_fps,
          phase = state_mod.get_state_name(G and G.STATE),
        })
        return true
      end
      local cl = hdr_block:lower():match("content%-length:%s*(%d+)")
      c.content_length = tonumber(cl) or 0
      if c.content_length > MAX_BODY_SIZE then
        send_http_json(c.sock, 413, "Payload Too Large", { error = "Request body too large" })
        return true
      end
      c.hdr_end = hdr_end
      c.headers_parsed = true
    elseif err == "closed" then
      pcall(function()
        c.sock:close()
      end)
      return true
    end
  else
    c.body_buf = c.buf:sub((c.hdr_end or 0) + 4)
  end

  if c.headers_parsed and #c.body_buf >= c.content_length then
    local body = c.body_buf:sub(1, c.content_length)
    handle_jsonrpc_body(c.sock, body)
    return true -- socket ownership passed to response or pending_job
  end

  if err == "closed" then
    pcall(function()
      c.sock:close()
    end)
    return true
  end

  return false
end

function M.update(dt)
  -- Measure real wall-clock FPS so occluded-window macOS App Nap (~1 FPS) is detected immediately!
  local now = socket.gettime()
  if M.last_wall_time then
    local wall_dt = now - M.last_wall_time
    if wall_dt > 0.0005 then
      local inst_fps = math.max(0.1, math.min(240.0, 1.0 / wall_dt))
      local alpha = math.min(0.85, wall_dt * 1.5)
      M.fps_ema = M.fps_ema * (1.0 - alpha) + inst_fps * alpha
    end
  end
  M.last_wall_time = now
  state_mod.live_fps = math.floor(M.fps_ema + 0.5)

  -- Always advance wall-clock toast animations/dismissal cleanly every frame!
  if actions_mod.update_toast then
    pcall(actions_mod.update_toast, dt or 0.016)
  end

  if not M.server_sock then
    return
  end

  -- 1. Accept any incoming connections
  while true do
    local client = M.server_sock:accept()
    if not client then
      break
    end
    client:settimeout(0)
    M.clients[#M.clients + 1] = {
      sock = client,
      buf = "",
      body_buf = "",
      headers_parsed = false,
      content_length = 0,
      age = 0,
    }
  end

  -- 2. Process active HTTP request reads
  for i = #M.clients, 1, -1 do
    local done = step_client(M.clients[i], dt or 0.016)
    if done then
      table.remove(M.clients, i)
    end
  end

  -- 3. Advance deferred action settlement check without blocking rendering!
  if M.pending_job then
    local job = M.pending_job
    -- Detect orphaned/disconnected client socket immediately so it never holds BUSY lock until timeout
    local ok_probe, _, probe_err = pcall(function()
      return job.sock:receive(1)
    end)
    if (not ok_probe) or probe_err == "closed" then
      pcall(function()
        job.sock:close()
      end)
      M.pending_job = nil
    else
      job.elapsed = job.elapsed + (dt or 0.016)
      local wall_elapsed = now - (job.started_at or now)
      if job.elapsed >= job.min_delay or wall_elapsed >= job.min_delay then
        local ok_chk, settled = pcall(job.check)
        if ok_chk and settled then
          M.pending_job = nil
          local st = state_mod.get_gamestate()
          st.action_performed = job.method
          st.settled = true
          if type(job.extra_fn) == "function" then
            local ok_ex, extra = pcall(job.extra_fn)
            if ok_ex and type(extra) == "table" then
              for k, v in pairs(extra) do
                st[k] = v
              end
            end
          end
          send_rpc_result(job.sock, job.req_id, st)
        elseif job.elapsed >= job.timeout or wall_elapsed >= (job.wall_timeout or 24.0) then
          M.pending_job = nil
          local st = state_mod.get_gamestate()
          st.action_performed = job.method
          st.settled = false
          st.warning = string.format(
            "Action timed out after %.1fs wall time (fps=%d) waiting for animation settlement; returning latest state",
            wall_elapsed,
            state_mod.live_fps or 0
          )
          if type(job.extra_fn) == "function" then
            local ok_ex, extra = pcall(job.extra_fn)
            if ok_ex and type(extra) == "table" then
              for k, v in pairs(extra) do
                st[k] = v
              end
            end
          end
          send_rpc_result(job.sock, job.req_id, st)
        end
      end
    end
  end
end

return M
