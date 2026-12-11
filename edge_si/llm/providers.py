"""
Concrete LLM providers. All use plain HTTP (httpx), so no vendor SDK is required.

  * OllamaClient  - local, offline, free (default). POST {host}/api/chat
  * OpenAIClient  - GPT-4o etc. POST {base}/chat/completions (also works with any
                    OpenAI-compatible server: LM Studio, vLLM, Groq, OpenRouter...)
  * GeminiClient  - Google Gemini. POST {base}/models/{model}:generateContent
  * MockLLM       - deterministic offline stand-in, used for tests and as the
                    safety net if the real model is down during the pitch.
"""
from __future__ import annotations

import json
import re
import time
from typing import Any, Dict, List, Optional

import httpx

from .base import LLMClient, LLMError, LLMMessage, LLMResponse


def _post(client: httpx.Client, url: str, payload: Dict[str, Any], headers: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    try:
        r = client.post(url, json=payload, headers=headers or {})
    except httpx.HTTPError as exc:
        raise LLMError(f"cannot reach {url.split('?')[0]}: {exc}") from exc
    if r.status_code >= 400:
        raise LLMError(f"{url.split('?')[0]} returned {r.status_code}: {r.text[:300]}")
    try:
        return r.json()
    except ValueError as exc:
        raise LLMError(f"non-JSON response from {url}") from exc


# --------------------------------------------------------------------- Ollama
class OllamaClient(LLMClient):
    provider = "ollama"

    def __init__(self, model: str = "llama3", host: str = "http://localhost:11434", num_ctx: int = 4096,
                 keep_alive: str = "30m", transport: Optional[httpx.BaseTransport] = None, **kw):
        super().__init__(model, **kw)
        self.host = host.rstrip("/")
        self.num_ctx = num_ctx
        self.keep_alive = keep_alive
        self._http = httpx.Client(timeout=self.timeout, transport=transport)

    def chat(self, messages, *, json_mode=False, temperature=None, max_tokens=None) -> LLMResponse:
        payload: Dict[str, Any] = {
            "model": self.model,
            "messages": [m.to_dict() for m in messages],
            "stream": False,
            "keep_alive": self.keep_alive,  # keeps the model warm in RAM -> low latency on stage
            "options": {
                "temperature": self.temperature if temperature is None else temperature,
                "num_predict": max_tokens or self.max_tokens,
                "num_ctx": self.num_ctx,
            },
        }
        if json_mode:
            payload["format"] = "json"
        t0 = time.perf_counter()
        data = _post(self._http, f"{self.host}/api/chat", payload)
        return LLMResponse(
            text=(data.get("message") or {}).get("content", ""),
            provider=self.provider,
            model=data.get("model", self.model),
            prompt_tokens=int(data.get("prompt_eval_count") or 0),
            completion_tokens=int(data.get("eval_count") or 0),
            latency_ms=round((time.perf_counter() - t0) * 1000, 1),
            raw=data,
        )

    def health(self) -> Dict[str, Any]:
        try:
            r = self._http.get(f"{self.host}/api/tags", timeout=3)
            models = [m.get("name") for m in r.json().get("models", [])]
            installed = any(n == self.model or n.split(":")[0] == self.model.split(":")[0] for n in models)
            return {"provider": self.provider, "model": self.model, "reachable": True,
                    "model_installed": installed, "installed_models": models}
        except Exception as exc:
            return {"provider": self.provider, "model": self.model, "reachable": False, "error": str(exc)}


# --------------------------------------------------------------------- OpenAI
class OpenAIClient(LLMClient):
    provider = "openai"

    def __init__(self, model: str = "gpt-4o", api_key: str = "", base_url: str = "https://api.openai.com/v1",
                 transport: Optional[httpx.BaseTransport] = None, **kw):
        super().__init__(model, **kw)
        if not api_key:
            raise LLMError("OPENAI_API_KEY is not set")
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self._http = httpx.Client(timeout=self.timeout, transport=transport)

    def chat(self, messages, *, json_mode=False, temperature=None, max_tokens=None) -> LLMResponse:
        payload: Dict[str, Any] = {
            "model": self.model,
            "messages": [m.to_dict() for m in messages],
            "temperature": self.temperature if temperature is None else temperature,
            "max_tokens": max_tokens or self.max_tokens,
        }
        if json_mode:
            payload["response_format"] = {"type": "json_object"}
        t0 = time.perf_counter()
        data = _post(self._http, f"{self.base_url}/chat/completions", payload,
                     {"Authorization": f"Bearer {self.api_key}"})
        try:
            text = data["choices"][0]["message"]["content"] or ""
        except (KeyError, IndexError) as exc:
            raise LLMError(f"unexpected OpenAI response: {str(data)[:200]}") from exc
        usage = data.get("usage") or {}
        return LLMResponse(text, self.provider, data.get("model", self.model),
                           int(usage.get("prompt_tokens", 0)), int(usage.get("completion_tokens", 0)),
                           round((time.perf_counter() - t0) * 1000, 1), data)


# --------------------------------------------------------------------- Gemini
class GeminiClient(LLMClient):
    provider = "gemini"

    def __init__(self, model: str = "gemini-3.8-flash", api_key: str = "",
                 base_url: str = "https://generativelanguage.googleapis.com/v1beta",
                 transport: Optional[httpx.BaseTransport] = None, **kw):
        super().__init__(model, **kw)
        if not api_key:
            raise LLMError("GEMINI_API_KEY is not set")
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self._http = httpx.Client(timeout=self.timeout, transport=transport)

    def chat(self, messages, *, json_mode=False, temperature=None, max_tokens=None) -> LLMResponse:
        system = "\n\n".join(m.content for m in messages if m.role == "system")
        contents = [
            {"role": "model" if m.role == "assistant" else "user", "parts": [{"text": m.content}]}
            for m in messages if m.role != "system"
        ]
        gen: Dict[str, Any] = {
            "temperature": self.temperature if temperature is None else temperature,
            "maxOutputTokens": max_tokens or self.max_tokens,
        }
        if json_mode:
            gen["responseMimeType"] = "application/json"
        payload: Dict[str, Any] = {"contents": contents, "generationConfig": gen}
        if system:
            payload["systemInstruction"] = {"parts": [{"text": system}]}
        t0 = time.perf_counter()
        data = _post(self._http, f"{self.base_url}/models/{self.model}:generateContent", payload,
                     {"x-goog-api-key": self.api_key})
        try:
            parts = data["candidates"][0]["content"]["parts"]
            text = "".join(p.get("text", "") for p in parts)
        except (KeyError, IndexError) as exc:
            raise LLMError(f"unexpected Gemini response: {str(data)[:200]}") from exc
        usage = data.get("usageMetadata") or {}
        return LLMResponse(text, self.provider, self.model,
                           int(usage.get("promptTokenCount", 0)), int(usage.get("candidatesTokenCount", 0)),
                           round((time.perf_counter() - t0) * 1000, 1), data)


# ----------------------------------------------------------------------- Mock
_AGENT_LINE_RE = re.compile(r"^-\s*([a-z0-9_]+)\s*:\s*(.+)$", re.M)
_WORD_RE = re.compile(r"[a-z0-9]+")


def _words(text: str) -> set:
    from ..core.embedder import STOPWORDS, _stem

    return {_stem(w) for w in _WORD_RE.findall(text.lower()) if w not in STOPWORDS}


class MockLLM(LLMClient):
    """
    Offline stand-in. In JSON mode it acts as an Organizer: it reads the agent
    list ("- agent_id: description") from the system prompt and picks the
    agent whose description shares most words with the user's request.
    """
    provider = "mock"

    def __init__(self, model: str = "edge-si-mock", **kw):
        super().__init__(model, **kw)

    @staticmethod
    def _approx_tokens(text: str) -> int:
        return max(1, len(text) // 4)

    def chat(self, messages, *, json_mode=False, temperature=None, max_tokens=None) -> LLMResponse:
        t0 = time.perf_counter()
        system = "\n".join(m.content for m in messages if m.role == "system")
        user = next((m.content for m in reversed(messages) if m.role == "user"), "")
        if json_mode and "Reply with a tool call" in system:
            # mock agent: pick the listed tool sharing most words with the request; leave args to the agent
            tools = re.findall(r"^-\s*([a-z_]+)\(.*?\):\s*(.+)$", system, re.M)
            words = _words(user)
            best = max(tools, key=lambda t: len(words & _words(t[0].replace("_", " ") + " " + t[1])),
                       default=("none", ""))
            text = json.dumps({"tool": best[0], "args": {}})
        elif json_mode:
            agents = _AGENT_LINE_RE.findall(system)
            words = _words(user)
            best, best_score = "none", 0
            for aid, desc in agents:
                score = len(words & _words(aid.replace("_", " ") + " " + desc))
                if score > best_score:
                    best, best_score = aid, score
            text = json.dumps({
                "agent_id": best,
                "task": user.strip()[:300],
                "reasoning": f"mock organizer matched {best_score} keyword(s)",
                "confidence": round(min(0.3 + 0.15 * best_score, 0.95), 2) if best != "none" else 0.0,
                "plan": [f"send task to {best}"] if best != "none" else ["ask the user to clarify"],
            })
        else:
            text = f"[mock {self.model}] Handled: {user.strip()[:200]}"
        prompt_tokens = sum(self._approx_tokens(m.content) for m in messages)
        return LLMResponse(text, self.provider, self.model, prompt_tokens, self._approx_tokens(text),
                           round((time.perf_counter() - t0) * 1000, 3))
