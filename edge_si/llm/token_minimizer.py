"""
Token Minimizer - "tool is called and complex making it make work for large
tokens and credits, we should add token minimizing model layer to avoid this".

Context-window compressor that runs before every Organizer / agent LLM call:

  1. normalise whitespace and drop empty or duplicate messages
  2. always keep the system prompt and the last N turns (recency)
  3. score older turns by semantic relevance to the current prompt and drop
     the irrelevant ones (the router's embedder is reused, so this costs ~0)
  4. shrink very long messages to head + tail
  5. fill the remaining token budget with the most relevant older turns,
     then put them back in chronological order

Returns the compressed messages plus stats (tokens before/after, % saved)
that the API exposes so judges can see the saving live.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional

import numpy as np

from ..core.embedder import Embedder, cosine
from .base import LLMMessage

_WS_RE = re.compile(r"\s+")


def count_tokens(text: str) -> int:
    """Cheap, provider-neutral estimate (~4 chars per token, never 0 for non-empty text)."""
    return 0 if not text else max(1, (len(text) + 3) // 4)


def messages_tokens(msgs: List[LLMMessage]) -> int:
    return sum(count_tokens(m.content) + 4 for m in msgs)  # +4 per-message overhead


def shrink(text: str, max_tokens: int) -> str:
    if count_tokens(text) <= max_tokens:
        return text
    keep = max_tokens * 4
    head, tail = text[: int(keep * 0.7)], text[-int(keep * 0.3):]
    return f"{head} …[trimmed]… {tail}"


@dataclass
class CompressionResult:
    messages: List[LLMMessage]
    original_tokens: int
    compressed_tokens: int
    dropped: int
    trimmed: int
    kept_scores: Dict[int, float] = field(default_factory=dict)
    summarized: int = 0      # Dynamic Verse ContextCompressor: older messages folded into one summary

    @property
    def saved_pct(self) -> float:
        if not self.original_tokens:
            return 0.0
        return round(100 * (1 - self.compressed_tokens / self.original_tokens), 1)

    def stats(self) -> Dict[str, float]:
        return {
            "original_tokens": self.original_tokens,
            "compressed_tokens": self.compressed_tokens,
            "saved_pct": self.saved_pct,
            "dropped_messages": self.dropped,
            "trimmed_messages": self.trimmed,
            "summarized_messages": self.summarized,
        }


class TokenMinimizer:
    def __init__(self, embedder: Embedder, budget: int = 1200, keep_last_turns: int = 2,
                 relevance_threshold: float = 0.12, max_message_tokens: int = 300):
        self.embedder = embedder
        self.budget = budget
        self.keep_last_turns = keep_last_turns
        self.relevance_threshold = relevance_threshold
        self.max_message_tokens = max_message_tokens
        # Dynamic Verse ContextCompressor: callable(dropped older messages) -> one dense paragraph, or None
        self.summarizer = None

    def compress(self, system: Optional[str], history: List[LLMMessage], prompt: str,
                 budget: Optional[int] = None) -> CompressionResult:
        budget = budget or self.budget
        sys_msgs = [LLMMessage("system", system)] if system else []
        user_msg = LLMMessage("user", prompt)
        original = messages_tokens(sys_msgs + history + [user_msg])

        # 1) normalise + dedupe
        cleaned: List[LLMMessage] = []
        seen = set()
        for m in history:
            c = _WS_RE.sub(" ", m.content).strip()
            key = (m.role, c.lower())
            if not c or key in seen:
                continue
            seen.add(key)
            cleaned.append(LLMMessage(m.role, c))

        # 2) recency window: last N user/assistant turns (a turn = 2 messages)
        n_recent = self.keep_last_turns * 2
        recent_idx = set(range(max(0, len(cleaned) - n_recent), len(cleaned)))

        # 3) relevance of older messages to the current prompt
        q = self.embedder.embed(prompt)
        scores: Dict[int, float] = {}
        for i, m in enumerate(cleaned):
            if i not in recent_idx:
                scores[i] = cosine(q, self.embedder.embed(m.content))

        # 4) trim long messages
        trimmed = 0
        for i, m in enumerate(cleaned):
            s = shrink(m.content, self.max_message_tokens)
            if s != m.content:
                trimmed += 1
                cleaned[i] = LLMMessage(m.role, s)

        # 5) fill the budget: fixed parts first, then relevant older turns best-first
        fixed = sys_msgs + [cleaned[i] for i in sorted(recent_idx)] + [user_msg]
        used = messages_tokens(fixed)
        keep = set(recent_idx)
        # ContextCompressor on: keep room for the summary of whatever older turns won't fit
        reserve = min(120, budget // 5) if (self.summarizer is not None and scores) else 0
        for i in sorted(scores, key=scores.get, reverse=True):
            if scores[i] < self.relevance_threshold:
                break
            cost = messages_tokens([cleaned[i]])
            if used + cost > budget - reserve:
                continue
            keep.add(i)
            used += cost

        # if even the recent window overflows the budget, drop oldest recent turns (never the prompt)
        ordered = sorted(keep)
        while ordered and messages_tokens(sys_msgs + [cleaned[i] for i in ordered] + [user_msg]) > budget:
            ordered.pop(0)

        # 6) ContextCompressor: older turns that did not fit are summarised instead of silently lost
        summarized = 0
        summary_msgs: List[LLMMessage] = []
        older_dropped = [cleaned[i] for i in range(len(cleaned)) if i not in ordered and i not in recent_idx]
        if self.summarizer is not None and older_dropped:
            room = budget - messages_tokens(sys_msgs + [cleaned[i] for i in ordered] + [user_msg]) - 4
            if room >= 24:
                try:
                    text = self.summarizer(older_dropped)
                except Exception:  # the compressor must never break a request
                    text = None
                if text:
                    summary_msgs = [LLMMessage("system", shrink("Summary of the earlier conversation: " + text,
                                                                min(room, 160)))]
                    summarized = len(older_dropped)

        final = sys_msgs + summary_msgs + [cleaned[i] for i in ordered] + [user_msg]
        return CompressionResult(
            messages=final,
            original_tokens=original,
            compressed_tokens=messages_tokens(final),
            dropped=len(history) - len(ordered),
            trimmed=trimmed,
            kept_scores={i: round(s, 3) for i, s in scores.items() if i in ordered},
            summarized=summarized,
        )
