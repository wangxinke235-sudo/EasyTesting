"""Minimal OpenAI-compatible chat client (stdlib + requests, no extra deps).

Config (configs/*.json -> "llm"):
  {"base_url": "http://host:8000/v1", "model": "...", "api_key": "...",
   "temperature": 0.1, "timeout": 60, "enabled": true}

The client is optional: when disabled/unset/unreachable, the agent falls back
to its deterministic investigation loop.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

import requests


@dataclass
class LlmConfig:
    base_url: str = ""
    model: str = ""
    api_key: str = ""
    temperature: float = 0.1
    timeout: float = 60.0
    enabled: bool = True
    tool_loop: bool = False

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "LlmConfig":
        d = data or {}
        return cls(
            base_url=str(d.get("base_url", "")).rstrip("/"),
            model=str(d.get("model", "")),
            api_key=str(d.get("api_key", "")),
            temperature=float(d.get("temperature", 0.1)),
            timeout=float(d.get("timeout", 60.0)),
            enabled=bool(d.get("enabled", True)),
            tool_loop=bool(d.get("tool_loop", False)),
        )

    @property
    def usable(self) -> bool:
        return self.enabled and bool(self.base_url) and bool(self.model)


class LlmError(RuntimeError):
    pass


class LlmClient:
    def __init__(self, cfg: LlmConfig) -> None:
        self.cfg = cfg

    def chat(self, messages: list[dict[str, Any]], *, tools: list[dict[str, Any]] | None = None,
             max_tokens: int = 2048, timeout: float | None = None) -> dict[str, Any]:
        """Return the first choice message dict (OpenAI chat.completions shape)."""
        url = f"{self.cfg.base_url}/chat/completions"
        headers = {"Content-Type": "application/json"}
        if self.cfg.api_key:
            headers["Authorization"] = f"Bearer {self.cfg.api_key}"
        payload: dict[str, Any] = {
            "model": self.cfg.model,
            "messages": messages,
            "temperature": self.cfg.temperature,
            "max_tokens": max_tokens,
        }
        if tools:
            payload["tools"] = tools
        session = requests.Session()
        host = (urlparse(url).hostname or "").lower()
        session.trust_env = host not in ("127.0.0.1", "localhost", "::1")
        try:
            resp = session.post(url, headers=headers, json=payload,
                                timeout=timeout if timeout and timeout > 0 else self.cfg.timeout)
        except requests.RequestException as exc:
            raise LlmError(f"LLM request failed: {exc}") from exc
        if resp.status_code >= 400:
            raise LlmError(f"LLM HTTP {resp.status_code}: {resp.text[:500]}")
        data = resp.json()
        choices = data.get("choices") or []
        if not choices:
            raise LlmError(f"LLM returned no choices: {str(data)[:500]}")
        msg = choices[0].get("message", {}) or {}
        if msg.get("content") is None:
            msg["content"] = ""
        return msg

    def complete_json(self, system: str, user: str, *, max_tokens: int = 1024) -> dict[str, Any]:
        msg = self.chat([
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ], max_tokens=max_tokens)
        content = msg.get("content") or ""
        content = _strip_fence(content)
        try:
            parsed = json.loads(content)
            return parsed if isinstance(parsed, dict) else {"result": parsed}
        except json.JSONDecodeError:
            return {"text": content}


def _strip_fence(text: str) -> str:
    t = text.strip()
    if t.startswith("```"):
        t = t.split("\n", 1)[1] if "\n" in t else t
        if t.endswith("```"):
            t = t[:-3]
    return t.strip()
