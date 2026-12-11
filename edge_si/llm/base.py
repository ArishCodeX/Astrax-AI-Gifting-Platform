"""
Model layer abstraction.

Every LLM backend (Ollama, OpenAI, Gemini, Mock) implements the same tiny
interface, so the Organizer and agents never know which provider is behind
them. Swap provider with one env variable: EDGE_SI_LLM_PROVIDER.
"""
from __future__ import annotations

import json
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional


class LLMError(RuntimeError):
    """Raised when a provider is unreachable or returns an unusable response."""


@dataclass
class LLMMessage:
    role: str  # "system" | "user" | "assistant"
    content: str

    def to_dict(self) -> Dict[str, str]:
        return {"role": self.role, "content": self.content}


@dataclass
class LLMResponse:
    text: str
    provider: str
    model: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    latency_ms: float = 0.0
    raw: Dict[str, Any] = field(default_factory=dict, repr=False)

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens

    def json(self) -> Dict[str, Any]:
        """Parse a JSON answer, tolerating ```json fences and chatter around the object."""
        return extract_json(self.text)


class LLMClient(ABC):
    provider: str = "base"

    def __init__(self, model: str, temperature: float = 0.2, max_tokens: int = 512, timeout: float = 60.0):
        self.model = model
        self.temperature = temperature
        self.max_tokens = max_tokens
        self.timeout = timeout

    @abstractmethod
    def chat(
        self,
        messages: List[LLMMessage],
        *,
        json_mode: bool = False,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
    ) -> LLMResponse: ...

    def health(self) -> Dict[str, Any]:
        return {"provider": self.provider, "model": self.model, "reachable": True}


_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.S)


def extract_json(text: str) -> Dict[str, Any]:
    candidates = [m.group(1) for m in _FENCE_RE.finditer(text)] + [text]
    for c in candidates:
        c = c.strip()
        try:
            obj = json.loads(c)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass
        start, end = c.find("{"), c.rfind("}")
        if start != -1 and end > start:
            try:
                obj = json.loads(c[start : end + 1])
                if isinstance(obj, dict):
                    return obj
            except json.JSONDecodeError:
                continue
    raise LLMError(f"model did not return valid JSON: {text[:200]!r}")
