"""
build_llm(): pick the provider from config / env variables.

    EDGE_SI_LLM_PROVIDER=ollama   EDGE_SI_OLLAMA_MODEL=llama3 (or qwen2.5)   <- default, offline, free
    EDGE_SI_LLM_PROVIDER=openai   OPENAI_API_KEY=sk-...  EDGE_SI_OPENAI_MODEL=gpt-4o
    EDGE_SI_LLM_PROVIDER=gemini   GEMINI_API_KEY=...     EDGE_SI_GEMINI_MODEL=gemini-3.8-flash
    EDGE_SI_LLM_PROVIDER=mock     (no model at all; for tests)

The returned client is wrapped in ResilientLLM: if the real model errors out
(Ollama not running, API quota, network), the call is answered by MockLLM and
the response is flagged, so the pitch demo never shows a stack trace.
"""
from __future__ import annotations

import os
import threading
import time
from typing import Any, Dict, List, Optional

from ..config import EdgeSIConfig
from .base import LLMClient, LLMError, LLMMessage, LLMResponse
from .providers import GeminiClient, MockLLM, OllamaClient, OpenAIClient


class ResilientLLM(LLMClient):
    def __init__(self, primary: LLMClient, fallback: Optional[LLMClient] = None,
                 max_concurrency: int = 2, queue_timeout_s: float = 60.0):
        super().__init__(primary.model, primary.temperature, primary.max_tokens, primary.timeout)
        self.primary = primary
        self.fallback = fallback
        self.provider = primary.provider
        # Part 6 anti-latency: at most N calls reach the model at once (a local Ollama serves one at a time);
        # the rest wait in line instead of overwhelming it.
        self.max_concurrency = max_concurrency
        self.queue_timeout_s = queue_timeout_s
        self._sem = threading.BoundedSemaphore(max_concurrency)
        self._waiting = 0
        self._in_flight = 0
        self._count_lock = threading.Lock()
        self.stats = {"calls": 0, "fallbacks": 0, "prompt_tokens": 0, "completion_tokens": 0, "last_error": None,
                      "queue_timeouts": 0, "max_waiting": 0, "total_wait_ms": 0.0}

    def _call_primary(self, messages: List[LLMMessage], **kw: Any) -> LLMResponse:
        with self._count_lock:
            self._waiting += 1
            self.stats["max_waiting"] = max(self.stats["max_waiting"], self._waiting)
        t0 = time.perf_counter()
        got = self._sem.acquire(timeout=self.queue_timeout_s)
        with self._count_lock:
            self._waiting -= 1
            self.stats["total_wait_ms"] += (time.perf_counter() - t0) * 1000
        if not got:
            self.stats["queue_timeouts"] += 1
            raise LLMError(f"LLM busy: waited {self.queue_timeout_s}s for a free model slot")
        with self._count_lock:
            self._in_flight += 1
        try:
            return self.primary.chat(messages, **kw)
        finally:
            with self._count_lock:
                self._in_flight -= 1
            self._sem.release()

    def load(self) -> Dict[str, Any]:
        return {"in_flight": self._in_flight, "waiting": self._waiting, "max_concurrency": self.max_concurrency,
                "max_waiting_seen": self.stats["max_waiting"], "queue_timeouts": self.stats["queue_timeouts"],
                "avg_wait_ms": round(self.stats["total_wait_ms"] / self.stats["calls"], 2) if self.stats["calls"] else 0.0}

    def chat(self, messages: List[LLMMessage], **kw: Any) -> LLMResponse:
        self.stats["calls"] += 1
        try:
            resp = self._call_primary(messages, **kw)
        except LLMError as exc:
            self.stats["last_error"] = str(exc)
            if not self.fallback:
                raise
            self.stats["fallbacks"] += 1
            resp = self.fallback.chat(messages, **kw)
            resp.raw = {"fallback_reason": str(exc)}
        self.stats["prompt_tokens"] += resp.prompt_tokens
        self.stats["completion_tokens"] += resp.completion_tokens
        return resp

    def health(self) -> Dict[str, Any]:
        h = self.primary.health()
        h["fallback"] = self.fallback.provider if self.fallback else None
        h["usage"] = dict(self.stats)
        return h


def _make_primary(cfg: EdgeSIConfig) -> LLMClient:
    common = dict(temperature=cfg.llm_temperature, max_tokens=cfg.llm_max_tokens, timeout=cfg.llm_timeout)
    p = cfg.llm_provider.lower()
    if p == "ollama":
        return OllamaClient(cfg.ollama_model, cfg.ollama_host, cfg.ollama_num_ctx, **common)
    if p == "openai":
        return OpenAIClient(cfg.openai_model, os.getenv("OPENAI_API_KEY", ""), cfg.openai_base_url, **common)
    if p == "gemini":
        key = os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY", "")
        return GeminiClient(cfg.gemini_model, key, **common)
    if p == "mock":
        return MockLLM(**common)
    raise LLMError(f"unknown LLM provider '{cfg.llm_provider}' (use ollama, openai, gemini or mock)")


def build_llm(cfg: EdgeSIConfig) -> LLMClient:
    fallback = MockLLM() if cfg.llm_fallback_to_mock else None
    try:
        primary = _make_primary(cfg)
    except LLMError as exc:  # e.g. missing API key
        if not fallback:
            raise
        print(f"[edge_si] {exc}; using offline mock LLM")
        primary = MockLLM()
    conc = dict(max_concurrency=cfg.llm_max_concurrency, queue_timeout_s=cfg.llm_queue_timeout_s)
    if isinstance(primary, MockLLM):
        return ResilientLLM(primary, None, **conc)
    return ResilientLLM(primary, fallback, **conc)
