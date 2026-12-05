"""Клиент MCP ЮKassa по протоколу streamable HTTP.

Свой небольшой клиент вместо SDK: нам нужны только initialize и tools/call,
а сессия MCP переподнимается сама, если сервер её забыл.
"""

from __future__ import annotations

import json
import threading
from decimal import Decimal

import httpx

PROTOCOL = "2025-06-18"


class KassaError(Exception):
    """Сервер ЮKassa вернул ошибку на вызов инструмента."""


def money(value: Decimal | float | str) -> dict:
    return {"value": f"{Decimal(str(value)):.2f}", "currency": "RUB"}


class KassaMCP:
    def __init__(self, url: str, token: str, timeout: float = 60):
        self.url = url
        self._headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        self._http = httpx.Client(timeout=timeout)
        self._session_id: str | None = None
        self._next_id = 0
        self._lock = threading.Lock()

    def _post(self, body: dict) -> dict | None:
        headers = dict(self._headers)
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        resp = self._http.post(self.url, json=body, headers=headers)
        # 404 по протоколу MCP значит «сессия забыта». 400 считаем тем же, только если сервер говорит о сессии.
        lost = resp.status_code == 404 or (resp.status_code == 400 and "session" in resp.text.lower())
        if lost and self._session_id and body.get("method") != "initialize":
            raise _SessionLost
        if resp.status_code >= 400:
            raise KassaError(f"HTTP {resp.status_code}: {resp.text[:300]}")
        if sid := resp.headers.get("Mcp-Session-Id"):
            self._session_id = sid
        if "id" not in body:
            return None
        return _parse(resp)

    def _request(self, method: str, params: dict | None = None) -> dict:
        self._next_id += 1
        msg = self._post({"jsonrpc": "2.0", "id": self._next_id, "method": method, "params": params or {}})
        if msg is None:
            raise KassaError(f"пустой ответ на {method}")
        if "error" in msg:
            raise KassaError(msg["error"].get("message", str(msg["error"])))
        return msg["result"]

    def _connect(self) -> None:
        self._session_id = None
        self._request(
            "initialize",
            {"protocolVersion": PROTOCOL, "capabilities": {}, "clientInfo": {"name": "abonement", "version": "0.1"}},
        )
        self._post({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def call(self, tool: str, args: dict) -> dict:
        """Вызвать инструмент и вернуть его ответ как словарь."""
        with self._lock:
            for attempt in range(2):
                if not self._session_id:
                    self._connect()
                try:
                    result = self._request("tools/call", {"name": tool, "arguments": args})
                    break
                except _SessionLost:
                    self._session_id = None
                    if attempt:
                        raise KassaError("сессия MCP не восстанавливается") from None
        text = "".join(c.get("text", "") for c in result.get("content", []) if c.get("type") == "text")
        if result.get("isError"):
            raise KassaError(text or "ошибка инструмента")
        if result.get("structuredContent"):
            return result["structuredContent"]
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return {"text": text}

    def tools(self) -> list[dict]:
        with self._lock:
            if not self._session_id:
                self._connect()
            return self._request("tools/list")["tools"]


class _SessionLost(Exception):
    pass


def _parse(resp: httpx.Response) -> dict | None:
    if "text/event-stream" in resp.headers.get("content-type", ""):
        for line in resp.text.splitlines():
            if line.startswith("data:"):
                data = json.loads(line[5:].strip())
                if "id" in data:
                    return data
        return None
    return resp.json()
