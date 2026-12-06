"""Async & sync JSON-RPC 2.0 client for talking to the in-game Lovely bridge."""

from __future__ import annotations

import asyncio
from typing import Any
import httpx

from auto_balatro.config import AutoBalatroConfig, load_config
from auto_balatro.models import GameStateModel


class BalatroRPCError(RuntimeError):
    def __init__(self, code: int, name: str, message: str) -> None:
        super().__init__(f"[{name} ({code})] {message}")
        self.code = code
        self.name = name
        self.message = message


class BalatroBridgeClient:
    def __init__(self, config: AutoBalatroConfig | None = None, timeout: float = 32.0) -> None:
        self.config = config or load_config()
        self.timeout = timeout
        self._req_id = 0
        self._async_client: httpx.AsyncClient | None = None
        self._client_loop: asyncio.AbstractEventLoop | None = None

    def _next_id(self) -> int:
        self._req_id += 1
        return self._req_id

    @property
    def _is_loopback(self) -> bool:
        return self.config.host in ("127.0.0.1", "localhost", "::1")

    def _get_async_client(self) -> httpx.AsyncClient:
        loop = asyncio.get_running_loop()
        if self._async_client is None or self._async_client.is_closed or self._client_loop is not loop:
            self._async_client = httpx.AsyncClient(
                timeout=self.timeout,
                trust_env=not self._is_loopback,
            )
            self._client_loop = loop
        return self._async_client

    async def aclose(self) -> None:
        if self._async_client is not None and not self._async_client.is_closed:
            await self._async_client.aclose()
        self._async_client = None

    async def call(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        payload = {
            "jsonrpc": "2.0",
            "id": self._next_id(),
            "method": method,
            "params": params or {},
        }
        client = self._get_async_client()
        try:
            resp = await client.post(self.config.rpc_url, json=payload)
            resp.raise_for_status()
            data = resp.json()
        except httpx.ConnectError as exc:
            raise BalatroRPCError(
                -32099,
                "CONNECTION_REFUSED",
                f"Cannot reach Balatro at {self.config.rpc_url}. "
                "Make sure Balatro was launched with Lovely (`uv run auto-balatro launch --background`).",
            ) from exc
        except httpx.HTTPError as exc:
            detail = str(exc) or repr(exc)
            raise BalatroRPCError(-32098, "HTTP_ERROR", f"{type(exc).__name__}: {detail}") from exc

        if data.get("error") is not None:
            err = data["error"]
            code = int(err.get("code", -32000))
            name = (err.get("data") or {}).get("name", "RPC_ERROR")
            msg = str(err.get("message", "Unknown error"))
            raise BalatroRPCError(code, name, msg)

        return data.get("result") or {}

    async def get_state(self, include_hidden: bool = False) -> GameStateModel:
        raw = await self.call("get_state", {"include_hidden": include_hidden})
        return GameStateModel.model_validate(raw)

    async def health(self) -> dict[str, Any]:
        return await self.call("health")

    def health_sync(self, timeout: float = 2.0) -> dict[str, Any]:
        payload = {"jsonrpc": "2.0", "id": 1, "method": "health", "params": {}}
        with httpx.Client(timeout=timeout, trust_env=not self._is_loopback) as client:
            resp = client.post(self.config.rpc_url, json=payload)
            resp.raise_for_status()
            data = resp.json()
            if data.get("error"):
                raise RuntimeError(str(data["error"]))
            return data.get("result") or {}
