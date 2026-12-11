"""
MemX - memory intelligence.

    ContextCompressor   older turns that no longer fit the token budget are summarised into ONE dense
                        paragraph (LLM; extractive when the model is the offline mock) instead of dropped
    StateSyncer         a MiniZenith duplicate gets the original's wiring at spawn and, on every run, is
                        bound to the exact same Journe 2.0 state object as the original (verified)
"""
from __future__ import annotations

import hashlib
import re
import threading
from collections import OrderedDict
from typing import Any, Callable, Dict, List, Optional

from ..ad_verse.base import ActionLog, ADAgent
from ..fusion import journe
from ..llm.base import LLMError, LLMMessage
from ..llm.token_minimizer import count_tokens
from .aurx import _fingerprint

SUMMARY_PROMPT = ("Summarize the following conversation history into exactly 2 dense sentences, keeping all "
                  "budget numbers and product IDs.")
SUMMARY_RETRY = ("Your summary broke the rules. Rewrite it as exactly 2 dense sentences (no lists, no preamble) and "
                 "include every one of these exactly as written: {missing}.")
_PRODUCT_ID_RE = re.compile(r"\b[A-Z]{1,3}\d{2,4}\b")
_BUDGET_RE = re.compile(r"(?:₹|\$|€|\b(?:rs\.?|inr|usd)\s*)\s?(\d[\d,]*(?:\.\d+)?)"
                        r"|(\d[\d,]*(?:\.\d+)?)\s*(?:rupees|inr|rs\b|usd|dollars|k\b)"
                        r"|\b(?:budget|under|below|within|max(?:imum)?|per|each|at|of|cap|total)\s+(?:of\s+)?(?:₹\s?)?(\d[\d,]*(?:\.\d+)?)",
                        re.I)
_SENT_SPLIT_RE = re.compile(r"(?<!\bRs\.)(?<!\be\.g\.)(?<!\bi\.e\.)(?<=[.!?])\s+(?=[A-Z][a-z]|[A-Z]{2,}\b|[₹\"(])")
_FACT_RE = re.compile(r"(₹\s?[\d,]+|\b\d[\d,]*(\.\d+)?\s?(hampers?|items?|kg|g|%|rupees|inr|days)\b|\bP\d{3}\b)", re.I)


# ============================================================ 5. ContextCompressor
class ContextCompressor(ADAgent):
    name, group = "context_compressor", "MemX"

    def __init__(self, log: ActionLog, llm_getter: Callable[[], Any], cache_size: int = 500):
        super().__init__(log)
        self.llm_getter = llm_getter
        self._cache: "OrderedDict[str, str]" = OrderedDict()
        self.cache_size = cache_size
        self._lock = threading.Lock()
        self.stats = {"summaries": 0, "cache_hits": 0, "messages_folded": 0, "tokens_in": 0, "tokens_out": 0,
                      "abstractive": 0, "extractive": 0, "llm_failures": 0}
        self.last_method: Optional[str] = None
        self.last_error: Optional[str] = None

    @staticmethod
    def extractive(msgs: List[LLMMessage]) -> str:
        """No-LLM summary: the first sentence of each turn, fact-bearing sentences first, numbers kept."""
        parts = []
        for m in msgs:
            sents = re.split(r"(?<=[.!?])\s+", m.content.strip())
            facts = [s for s in sents if _FACT_RE.search(s)]
            pick = (facts or sents)[0][:160] if sents else ""
            if pick:
                parts.append(("User asked: " if m.role == "user" else "Assistant: ") + pick.rstrip("."))
        return "; ".join(parts) + "." if parts else ""

    # ---------------------------------------------------------- abstractive
    @staticmethod
    def required_facts(transcript: str) -> List[str]:
        """What a summary may not lose: every product ID and every budget / price number in the history."""
        ids = list(dict.fromkeys(_PRODUCT_ID_RE.findall(transcript)))
        nums = []
        for m in _BUDGET_RE.finditer(transcript):
            n = next(g for g in m.groups() if g)
            n = n.replace(",", "").rstrip(".")
            if n and n not in nums:
                nums.append(n)
        return ids + nums

    @staticmethod
    def sentences(text: str) -> List[str]:
        return [x.strip() for x in _SENT_SPLIT_RE.split(text.strip()) if x.strip()]

    @staticmethod
    def missing(text: str, required: List[str]) -> List[str]:
        flat = text.replace(",", "")
        return [r for r in required if not re.search(r"(?<![\w.])" + re.escape(r) + r"(?![\w])", flat)]

    @classmethod
    def enforce(cls, text: str, required: List[str]) -> str:
        """Last resort after one retry: exactly 2 sentences, every missing figure folded into the 2nd one."""
        sents = cls.sentences(re.sub(r"\s*\n+\s*[-*\u2022]?\s*", " ", text))
        if not sents:
            return ""
        first = sents[0].rstrip()
        rest = " ".join(x.rstrip(".!?") + ";" for x in sents[1:]).rstrip(";").strip()
        if first[-1] not in ".!?":
            first += "."
        miss = cls.missing(first + " " + rest, required)
        if miss:
            rest = (rest + "; " if rest else "") + "key figures kept: " + ", ".join(miss)
        if not rest:
            rest = "No further budget numbers or product IDs were discussed"
        rest = rest[0].upper() + rest[1:]
        return f"{first} {rest.rstrip('.!?;')}."

    def _ask(self, llm, transcript: str, extra: Optional[str] = None) -> str:
        msgs = [LLMMessage("system", SUMMARY_PROMPT), LLMMessage("user", transcript[:6000])]
        if extra:
            msgs.append(LLMMessage("user", extra))
        resp = llm.chat(msgs, temperature=0.0, max_tokens=200)
        if isinstance(getattr(resp, "raw", None), dict) and resp.raw.get("fallback_reason"):
            raise LLMError(f"primary model unavailable: {resp.raw['fallback_reason']}")   # the mock answered
        return (resp.text or "").strip()

    def abstractive(self, transcript: str) -> Optional[Dict[str, Any]]:
        """LLM summary in exactly 2 dense sentences; one corrective retry; None if the LLM fails."""
        llm = self.llm_getter()
        if llm is None or getattr(llm, "provider", "mock") == "mock":
            return None
        required = self.required_facts(transcript)
        try:
            text = self._ask(llm, transcript)
            if not text:
                return None
            retried = False
            miss = self.missing(text, required)
            if len(self.sentences(text)) != 2 or miss:
                retried = True
                problems = miss or ["(no missing figures - just fix the sentence count)"]
                again = self._ask(llm, transcript, SUMMARY_RETRY.format(missing=", ".join(problems)))
                if again:
                    text = again
        except LLMError as exc:
            self.stats["llm_failures"] = self.stats.get("llm_failures", 0) + 1
            self.last_error = str(exc)[:200]
            return None
        forced = len(self.sentences(text)) != 2 or bool(self.missing(text, required))
        if forced:
            text = self.enforce(text, required)
        return {"text": text, "retried": retried, "forced": forced, "required": len(required)}

    def summarize(self, msgs: List[LLMMessage]) -> Optional[str]:
        key = hashlib.sha1("\n".join(f"{m.role}:{m.content}" for m in msgs).encode()).hexdigest()
        with self._lock:
            if key in self._cache:
                self._cache.move_to_end(key)
                self.stats["cache_hits"] += 1
                return self._cache[key]
        transcript = "\n".join(f"{m.role.upper()}: {m.content}" for m in msgs)
        got = self.abstractive(transcript)
        if got is not None:
            text, method = got["text"], "abstractive"
        else:   # only when the LLM is unavailable or failed
            text, method, got = self.extractive(msgs), "extractive", {}
        if not text:
            return None
        t_in, t_out = count_tokens(transcript), count_tokens(text)
        with self._lock:
            self._cache[key] = text
            while len(self._cache) > self.cache_size:
                self._cache.popitem(last=False)
            self.stats["summaries"] += 1
            self.stats[method] = self.stats.get(method, 0) + 1
            self.stats["messages_folded"] += len(msgs)
            self.stats["tokens_in"] += t_in
            self.stats["tokens_out"] += t_out
            self.last_method = method
        self.act("history_summarised", f"Folded {len(msgs)} older messages into "
                 f"{'2 sentences' if method == 'abstractive' else 'one paragraph'} ({t_in} -> {t_out} tokens, {method})",
                 "COMPRESS", messages=len(msgs), tokens_before=t_in, tokens_after=t_out, method=method,
                 **{k: v for k, v in got.items() if k != "text"})
        return text

    def status(self) -> Dict[str, Any]:
        return {**super().status(), **self.stats}


# ================================================================ 6. StateSyncer
WIRING = ("controls", "mesh", "communicator")


class StateSyncer(ADAgent):
    name, group = "state_syncer", "MemX"

    def __init__(self, log: ActionLog, runtime, memory):
        super().__init__(log)
        self.runtime, self.memory = runtime, memory
        self.binds = 0
        self.mismatches = 0

    def on_spawn(self, agent_id: str, lane: str, dup) -> Dict[str, Any]:
        """MiniZenith listener: the duplicate gets the original's live wiring the moment it is created."""
        orig = self.runtime.get(agent_id)
        copied = []
        for attr in WIRING:
            if orig is not None and getattr(dup, attr, None) is not getattr(orig, attr, None):
                setattr(dup, attr, getattr(orig, attr, None))
                copied.append(attr)
        live = sum(1 for s in getattr(self.memory, "_state", {}).values() if (s.get("journe") or {}).get("facts"))
        return self.act("duplicate_synced", f"{lane} wired like {agent_id} and attached to the shared Journe 2.0 "
                        f"store ({live} live conversation(s))", "SYNC", target_agent=agent_id, duplicate=lane,
                        copied=copied, live_sessions=live)

    def bind(self, agent_id: str, lane: str, dup, session_id: str, state: Dict[str, Any],
             request_id: str = "-", expected: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Before a duplicate runs: it must see the very same Journe object the original would see
        (for a parallel DAG node that is the node's own deep copy, passed as `expected`)."""
        canonical = expected if expected is not None else self.memory.state(session_id)
        same = canonical is state
        if not same:   # never let a duplicate work on a stale copy
            self.mismatches += 1
            state.clear()
            state.update(canonical)
        self.binds += 1
        info = {"duplicate": lane, "same_state_object": same, "journe_keys": journe.keys(canonical),
                "fingerprint": _fingerprint(canonical)}
        self.act("duplicate_bound", f"{lane} bound to session {session_id}'s Journe 2.0 "
                 f"({len(info['journe_keys'])} keys, fingerprint {info['fingerprint']})", "SYNC",
                 request_id=request_id, session_id=session_id, target_agent=agent_id, **info)
        return info

    def status(self) -> Dict[str, Any]:
        return {**super().status(), "binds": self.binds, "mismatches_fixed": self.mismatches}
