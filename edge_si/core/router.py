"""
Semantic Router - "KV cache concept, but for agentic routing".

Flow for every prompt (matches notebook page 1):

    user prompt
        -> embed into vector                     (Embedder)
        -> look up cached layer                  (VectorCache)
            HIT  (similar prompt already routed) -> reuse cached route path instantly
            MISS -> hybrid semantic matching:
                      semantic  = cosine(prompt, agent profile + examples)
                      lexical   = BM25-style keyword overlap
                      prior     = how often this agent was the right answer before
                    -> best agent, or escalate to Organizer LLM if confidence is low
        -> store prompt vector + route path + metadata in cached layer
"""
from __future__ import annotations

import math
import time
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

import numpy as np

from ..agents.catalog import ORGANIZER_ID, AgentCatalog, AgentProfile
from ..config import EdgeSIConfig
from .embedder import Embedder, _stem, cosine, tokenize
from .vector_cache import VectorCache


@dataclass
class CandidateScore:
    agent_id: str
    semantic: float
    lexical: float
    prior: float
    total: float


@dataclass
class RouteDecision:
    agent_id: str
    confidence: float
    source: str  # "kv_cache" | "hybrid" | "escalate"
    route_path: List[str]
    cache_entry_id: Optional[str] = None
    matched_prompt: Optional[str] = None
    similarity: Optional[float] = None
    candidates: List[CandidateScore] = field(default_factory=list)
    metadata: Dict[str, Any] = field(default_factory=dict)
    latency_ms: float = 0.0

PRIOR_BASE_AGENTS = 4  # catalog size the hybrid weights were tuned on


class SemanticRouter:
    def __init__(self, embedder: Embedder, cache: VectorCache, catalog: AgentCatalog, cfg: EdgeSIConfig):
        self.embedder = embedder
        self.cache = cache
        self.catalog = catalog
        self.cfg = cfg
        self._agent_vecs: Dict[str, np.ndarray] = {}
        self._agent_terms: Dict[str, Counter] = {}
        self._idf: Dict[str, float] = {}
        self.reindex_agents()

    # ------------------------------------------------------------- indexing
    def reindex_agents(self) -> None:
        """Pre-compute each agent's vectors and keyword index. Call after (un)registering agents."""
        self._agent_vecs.clear()
        self._agent_terms.clear()
        df: Counter = Counter()
        for a in self.catalog.all():
            texts = [a.routing_text()] + a.examples
            self._agent_vecs[a.id] = self.embedder.embed_many(texts)
            terms = Counter(_stem(t) for t in tokenize(" ".join(texts + a.keywords * 2)))
            self._agent_terms[a.id] = terms
            df.update(set(terms))
        n = max(len(self._agent_terms), 1)
        self._idf = {t: math.log(1 + (n - c + 0.5) / (c + 0.5)) for t, c in df.items()}

    # --------------------------------------------------------------- scoring
    def _semantic(self, vec: np.ndarray, agent_id: str) -> float:
        m = self._agent_vecs[agent_id]
        if m.shape[0] == 0:
            return 0.0
        sims = m @ vec
        # blend best match with mean so one lucky example doesn't dominate
        return float(0.7 * sims.max() + 0.3 * sims.mean())

    def _lexical(self, query_terms: List[str], agent_id: str, k1: float = 1.2) -> float:
        terms = self._agent_terms[agent_id]
        if not query_terms:
            return 0.0
        score = 0.0
        for t in set(query_terms):
            tf = terms.get(t, 0)
            if tf:
                score += self._idf.get(t, 0.0) * (tf * (k1 + 1)) / (tf + k1)
        max_possible = sum(self._idf.get(t, 0.0) * (k1 + 1) for t in set(query_terms)) or 1.0
        return min(score / max_possible, 1.0)

    def _priors(self) -> Dict[str, float]:
        """Agents that were chosen (and not invalidated) more often get a small boost (Laplace-smoothed)."""
        counts: Counter = Counter()
        for e in self.cache.entries():
            if e.valid and e.metadata.get("agent_id"):
                counts[e.metadata["agent_id"]] += 1 + e.hits
        total = sum(counts.values())
        k = max(len(self._agent_vecs), 1)
        # A plain share shrinks as agents are added (1/4 with 4 agents, 1/10 with 10), which would lower every
        # route's confidence just because the swarm grew. Rescale so a uniform prior is worth the same as it was
        # with the 4 agents the weights were tuned on.
        scale = k / PRIOR_BASE_AGENTS
        return {a: min(1.0, scale * (counts.get(a, 0) + 1) / (total + k)) for a in self._agent_vecs}

    def hybrid_match(self, prompt: str, vec: np.ndarray) -> List[CandidateScore]:
        q_terms = [_stem(t) for t in tokenize(prompt)]
        priors = self._priors()
        w_s, w_l, w_p = self.cfg.hybrid_semantic_weight, self.cfg.hybrid_lexical_weight, self.cfg.hybrid_prior_weight
        out = []
        for aid in self._agent_vecs:
            s = max(self._semantic(vec, aid), 0.0)
            l = self._lexical(q_terms, aid)
            p = priors.get(aid, 0.0)
            out.append(CandidateScore(aid, round(s, 4), round(l, 4), round(p, 4), round(w_s * s + w_l * l + w_p * p, 4)))
        out.sort(key=lambda c: c.total, reverse=True)
        return out

    # ----------------------------------------------------------------- route
    def route(self, prompt: str, user_id: str = "anonymous", extra_metadata: Optional[Dict[str, Any]] = None) -> RouteDecision:
        t0 = time.perf_counter()
        prompt = prompt.strip()
        vec = self.embedder.embed(prompt)

        # 1) KV-style route cache
        hits = self.cache.search(vec, k=1)
        if hits:
            entry, sim = hits[0]
            cached_agent = entry.metadata.get("agent_id")
            if sim >= self.cfg.route_cache_threshold and (cached_agent in self.catalog or cached_agent == ORGANIZER_ID):
                self.cache.touch(entry.id)
                return RouteDecision(
                    agent_id=cached_agent,
                    confidence=round(sim, 4),
                    source="kv_cache",
                    route_path=list(entry.metadata.get("route_path", [cached_agent])),
                    cache_entry_id=entry.id,
                    matched_prompt=entry.prompt,
                    similarity=round(sim, 4),
                    metadata={"linked_prompts": len(entry.links)},
                    latency_ms=round((time.perf_counter() - t0) * 1000, 3),
                )

        # 2) Hybrid semantic matching fallback
        candidates = self.hybrid_match(prompt, vec)
        best = candidates[0] if candidates else None
        if best is None or best.total < self.cfg.min_route_confidence:
            agent_id, source, path = ORGANIZER_ID, "escalate", ["router", ORGANIZER_ID]
            confidence = best.total if best else 0.0
        else:
            agent_id, source, path = best.agent_id, "hybrid", ["router", best.agent_id]
            confidence = best.total
        agent: Optional[AgentProfile] = self.catalog.get(agent_id)

        # 3) Convert the raw request into metadata and store the routing path in the cached layer
        metadata: Dict[str, Any] = {
            "agent_id": agent_id,
            "route_path": path,
            "source": source,
            "confidence": round(confidence, 4),
            "user_id": user_id,
            "keywords": sorted(set(tokenize(prompt)))[:20],
            "tools": agent.tools if agent else [],
            "sensitivity": agent.sensitivity if agent else "standard",
        }
        if extra_metadata:
            metadata["extra"] = extra_metadata
        # Escalations are cached too: Part 2's Organizer will overwrite the route once it decides.
        entry = self.cache.add(prompt, vec, metadata)

        return RouteDecision(
            agent_id=agent_id,
            confidence=round(confidence, 4),
            source=source,
            route_path=path,
            cache_entry_id=entry.id,
            candidates=candidates[:5],
            metadata={"linked_prompts": len(entry.links)},
            latency_ms=round((time.perf_counter() - t0) * 1000, 3),
        )

    # ------------------------------------------------------------- feedback
    def correct_route(self, cache_entry_id: str, correct_agent_id: str, reason: str = "") -> bool:
        """Used by CRAG / Organizer / Human SI to fix a cached route ("fixed and updated")."""
        if correct_agent_id != ORGANIZER_ID and correct_agent_id not in self.catalog:
            raise ValueError(f"unknown agent '{correct_agent_id}'")
        entry = self.cache.get(cache_entry_id)
        if not entry:
            return False
        history = entry.metadata.get("corrections", [])
        history.append({"from": entry.metadata.get("agent_id"), "to": correct_agent_id, "reason": reason, "at": time.time()})
        entry.valid = True
        return self.cache.update_metadata(
            cache_entry_id,
            agent_id=correct_agent_id,
            route_path=["router", correct_agent_id],
            source="corrected",
            corrections=history,
        )
