"""Minimal chat client for OpenAI-compatible APIs (Groq, Gemini). Standard library only.

Keys and addresses come from the environment (see code/.env.example). Nothing is hard-coded.
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request

DEFAULT_MODELS = {"groq": "openai/gpt-oss-20b", "gemini": "gemini-2.5-flash"}  # override with AGENT_MODEL


class LLMError(Exception):
    """The model could not be reached or gave an unusable reply."""


class ToolParseError(LLMError):
    """The provider could not parse the tool call the model wrote (HTTP 400). Asking again usually works."""


class ChatClient:
    def __init__(self, provider: str, url: str, api_key: str, model: str, timeout: int = 60, retries: int = 3):
        self.provider, self.url, self.api_key, self.model = provider, url, api_key, model
        self.timeout, self.retries = timeout, retries

    def chat(self, messages: list[dict], tools: list[dict]) -> dict:
        """Send one request and return the assistant message. Retries rate limits and server errors."""
        body = json.dumps({"model": self.model, "messages": messages, "tools": tools, "tool_choice": "auto", "temperature": 0}).encode()
        req = urllib.request.Request(
            self.url, data=body, method="POST",
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "Authorization": f"Bearer {self.api_key}",
                # Some providers sit behind a firewall that rejects Python's default user agent with HTTP 403.
                "User-Agent": "uc3-incident-agent/1.0",
            },
        )
        last = "no attempt made"
        for attempt in range(self.retries + 1):
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    data = json.loads(resp.read().decode())
                return data["choices"][0]["message"]
            except urllib.error.HTTPError as e:
                last = f"HTTP {e.code}"
                try:
                    detail = e.read().decode("utf-8", "replace")[:200]  # the provider's own error text (never contains our key)
                except Exception:
                    detail = ""
                if detail:
                    last += f" {detail}"
                if e.code in (429, 500, 502, 503, 504) and attempt < self.retries:
                    wait = min(float(e.headers.get("Retry-After", 2 ** attempt * 2)), 20.0)
                    time.sleep(wait)
                    continue
                if e.code == 400 and ("failed_generation" in last or "Parsing failed" in last or "tool_use_failed" in last):
                    raise ToolParseError(f"{self.provider} could not parse the model's tool call") from e
                raise LLMError(f"{self.provider} request failed: {last}") from e
            except (urllib.error.URLError, TimeoutError, OSError) as e:
                last = f"{type(e).__name__}"
                if attempt < self.retries:
                    time.sleep(2 ** attempt)
                    continue
                raise LLMError(f"{self.provider} unreachable: {last}") from e
            except (KeyError, IndexError, json.JSONDecodeError) as e:
                raise LLMError(f"{self.provider} returned an unexpected reply") from e
        raise LLMError(f"{self.provider} failed after retries: {last}")


def client_from_env() -> ChatClient | None:
    """Build a client from the environment, or return None (agent off) if there is no key or AGENT=off."""
    if os.environ.get("AGENT", "").strip().lower() in ("off", "0", "false", "no"):
        return None
    wanted = os.environ.get("AGENT_PROVIDER", "").strip().lower()
    groq_key, gem_key = os.environ.get("GROQ_API_KEY", "").strip(), os.environ.get("GEMINI_API_KEY", "").strip()
    provider = wanted or ("groq" if groq_key else "gemini" if gem_key else "")
    if provider == "groq" and groq_key:
        base = os.environ.get("GROQ_BASE_URL", "https://api.groq.com").rstrip("/")
        url, key = base + "/openai/v1/chat/completions", groq_key
    elif provider == "gemini" and gem_key:
        base = os.environ.get("GEMINI_BASE_URL", "https://generativelanguage.googleapis.com").rstrip("/")
        url, key = base + "/v1beta/openai/chat/completions", gem_key
    else:
        return None
    return ChatClient(provider, url, key, os.environ.get("AGENT_MODEL") or DEFAULT_MODELS[provider])
