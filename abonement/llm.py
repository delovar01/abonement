"""Языковая модель с вызовом функций: GigaChat основная, бесплатная модель OpenRouter запасная.

У бесплатного GigaChat один поток. Запросы идут по очереди, а если очередь ждёт дольше
нескольких секунд или GigaChat ответил ошибкой, запрос уходит запасной модели.
"""

from __future__ import annotations

import json
import logging
import ssl
import threading
import time
import uuid
from dataclasses import dataclass, field

import httpx

from . import config

log = logging.getLogger(__name__)

GIGA_AUTH = "https://ngw.devices.sberbank.ru:9443/api/v2/oauth"
GIGA_CHAT = "https://gigachat.devices.sberbank.ru/api/v1/chat/completions"
OPENROUTER = "https://openrouter.ai/api/v1/chat/completions"


@dataclass
class Call:
    name: str
    args: dict
    id: str = ""


@dataclass
class Reply:
    text: str
    calls: list[Call] = field(default_factory=list)
    model: str = ""
    raw: dict = field(default_factory=dict)


class GigaChat:
    def __init__(self):
        self.key = config.env("GIGACHAT_AUTH_KEY", "")
        self.scope = config.env("GIGACHAT_SCOPE", "GIGACHAT_API_PERS")
        self.model = config.env("GIGACHAT_MODEL", "GigaChat-2-Max")
        ca = config.env("GIGACHAT_CA_BUNDLE", "")
        verify: ssl.SSLContext | bool = ssl.create_default_context(cafile=ca) if ca else True
        self.http = httpx.Client(timeout=60, verify=verify)
        self._token, self._exp = "", 0.0
        self.lock = threading.Semaphore(1)

    @property
    def ready(self) -> bool:
        return bool(self.key)

    def _auth(self) -> str:
        if time.time() < self._exp - 60:
            return self._token
        r = self.http.post(
            GIGA_AUTH,
            data={"scope": self.scope},
            headers={"Authorization": "Basic " + self.key, "RqUID": str(uuid.uuid4()), "Accept": "application/json"},
        )
        r.raise_for_status()
        d = r.json()
        self._token, self._exp = d["access_token"], d["expires_at"] / 1000
        return self._token

    def chat(self, messages: list[dict], tools: list[dict]) -> Reply:
        body = {
            "model": self.model,
            "messages": [_to_giga(m) for m in messages],
            "functions": [t["function"] for t in tools],
            "function_call": "auto",
            "temperature": 0.1,
        }
        r = self.http.post(GIGA_CHAT, json=body, headers={"Authorization": "Bearer " + self._auth()})
        r.raise_for_status()
        m = r.json()["choices"][0]["message"]
        calls = []
        if fc := m.get("function_call"):
            args = fc.get("arguments") or {}
            if isinstance(args, str):
                args = json.loads(args or "{}")
            calls.append(Call(fc["name"], args, m.get("functions_state_id", "")))
        return Reply(m.get("content") or "", calls, self.model, m)


class OpenRouter:
    def __init__(self):
        self.key = config.env("OPENROUTER_API_KEY", "")
        self.model = config.env("OPENROUTER_MODEL", "nvidia/nemotron-3-ultra-550b-a55b:free")
        self.http = httpx.Client(timeout=90)

    @property
    def ready(self) -> bool:
        return bool(self.key)

    def chat(self, messages: list[dict], tools: list[dict]) -> Reply:
        r = self.http.post(
            OPENROUTER,
            json={"model": self.model, "messages": [_to_openai(m) for m in messages], "tools": tools, "temperature": 0.1},
            headers={"Authorization": "Bearer " + self.key},
        )
        r.raise_for_status()
        d = r.json()
        if "choices" not in d:
            raise RuntimeError(str(d.get("error", d))[:200])
        m = d["choices"][0]["message"]
        calls = [
            Call(tc["function"]["name"], json.loads(tc["function"].get("arguments") or "{}"), tc.get("id", ""))
            for tc in (m.get("tool_calls") or [])[:1]
        ]
        return Reply(m.get("content") or "", calls, self.model, m)


class LLM:
    """Очередь в GigaChat и переключение на запасную модель."""

    def __init__(self, wait_seconds: float = 8):
        self.main = GigaChat()
        self.spare = OpenRouter()
        self.wait = wait_seconds

    def chat(self, messages: list[dict], tools: list[dict]) -> Reply:
        if self.main.ready and self.main.lock.acquire(timeout=self.wait):
            try:
                return self.main.chat(messages, tools)
            except Exception as e:  # noqa: BLE001
                log.warning("GigaChat не ответил: %s", e)
            finally:
                self.main.lock.release()
        if not self.spare.ready:
            raise RuntimeError("нет доступной модели")
        return self.spare.chat(messages, tools)


# Внутри агента сообщения хранятся в одном виде, под каждую модель переводятся здесь.
# {"role": "assistant", "content": "...", "call": {"name", "args", "id"}}
# {"role": "tool", "name": "...", "content": "...", "id": "..."}


def _to_giga(m: dict) -> dict:
    if m["role"] == "assistant" and m.get("call"):
        out = {
            "role": "assistant",
            "content": m.get("content") or "",
            "function_call": {"name": m["call"]["name"], "arguments": m["call"]["args"]},
        }
        if m["call"].get("id"):
            out["functions_state_id"] = m["call"]["id"]
        return out
    if m["role"] == "tool":
        return {"role": "function", "name": m["name"], "content": m["content"]}
    return {"role": m["role"], "content": m["content"]}


def _to_openai(m: dict) -> dict:
    if m["role"] == "assistant" and m.get("call"):
        cid = m["call"].get("id") or "call_1"
        return {
            "role": "assistant",
            "content": m.get("content") or "",
            "tool_calls": [
                {
                    "id": cid,
                    "type": "function",
                    "function": {"name": m["call"]["name"], "arguments": json.dumps(m["call"]["args"], ensure_ascii=False)},
                }
            ],
        }
    if m["role"] == "tool":
        return {"role": "tool", "tool_call_id": m.get("id") or "call_1", "content": m["content"]}
    return {"role": m["role"], "content": m["content"]}
