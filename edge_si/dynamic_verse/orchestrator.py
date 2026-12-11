"""
DynamicVerseOrchestrator - Pyramid Verse Part 3: the Dynamic Routing Verse (AurX, MemX, CerX).

Where each agent sits in a sub-organizer's pipeline:

    prompt ─► Antibot
          ─► IntentClassifier ............ zero-shot: embedding >= 0.75, else LLM JSON (AurX)
          ─► TimeTravelerAgent ........... "go back to the previous hamper" -> restore, done   (AurX)
          ─► TaskPrioritizer ............. multi-task -> DAG; a level's nodes run in parallel (CerX)
          │      └─ each node: the normal agent path below; ResultSynthesizer merges  (CerX)
          ─► Semantic Router ─► Organizer decide
          ─► SemanticRouterV2 ............ ambiguous first message -> clarifying question   (AurX)
          ─► FallbackRouter .............. tripped agent -> backup agent / Human SI   (AurX)
          ─► agent (MiniZenith lane; StateSyncer binds a duplicate to Journe)        (MemX)
          │      ├─ ContextCompressor .... old history -> 2-sentence LLM summary (TokenMinimizer)  (MemX)
          │      └─ CrossAgentCommunicator  e.g. Tax asks Shipping in real time      (CerX)
          ─► HallucinationChecker ........ NLI cross-encoder + maths, then global CRAG (CerX)
          ─► Treewinder; TimeTraveler stores a new Journe version

Every action is a `dynamic_verse` block in the Treewinder ledger.
"""
from __future__ import annotations

from typing import Any, Dict

from ..ad_verse.base import ActionLog
from ..infra.dag_pool import shared_dag_pool
from .aurx import FallbackRouter, IntentClassifier, SemanticRouterV2, TimeTravelerAgent
from .cerx import CrossAgentCommunicator, HallucinationChecker, ResultSynthesizer, TaskPrioritizer
from .memx import ContextCompressor, StateSyncer

KIND = "dynamic_verse"


class DynamicVerseOrchestrator:
    def __init__(self, engine, *, fallback_threshold: int = 3, fallback_probe_s: float = 60.0,
                 clarify_margin: float = 0.03, clarify_max_confidence: float = 0.35, time_travel_versions: int = 20,
                 compress_history: bool = True, intent_route_threshold: float = 0.75,
                 intent_llm_threshold: float = 0.5, dag_max_parallel: int = 4, nli_enabled: bool = True,
                 nli_model: str = "cross-encoder/nli-MiniLM2-L6-H768", cross_encoder=None,
                 dag_pool_workers: int = 10):
        e = engine
        self.engine = e
        self.log = ActionLog(e.treewinder, kind=KIND, link_requests=False)
        # ---- AurX
        self.intents = IntentClassifier(self.log, e.catalog, e.embedder, lambda: e.llm, intent_route_threshold,
                                        intent_llm_threshold)
        self.router_v2 = SemanticRouterV2(self.log, e.catalog, clarify_margin, clarify_max_confidence)
        self.fallback = FallbackRouter(self.log, fallback_threshold, fallback_probe_s)
        self.time_traveler = TimeTravelerAgent(self.log, time_travel_versions, memory=e.memory)
        # ---- MemX
        self.compressor = ContextCompressor(self.log, lambda: e.llm)
        self.state_syncer = StateSyncer(self.log, e.runtime, e.memory)
        # ---- CerX
        self.hallucination = HallucinationChecker(self.log, e.embedder, model_name=nli_model, enabled=nli_enabled,
                                                  cross_encoder=cross_encoder)
        self.prioritizer = TaskPrioritizer(self.log)
        self.communicator = CrossAgentCommunicator(self.log, e.runtime, e.agent_locks, lambda: e.mesh)
        self.synthesizer = ResultSynthesizer(self.log)
        self.compress_history = compress_history
        self.dag_max_parallel = max(1, dag_max_parallel)
        self.dag_pool = shared_dag_pool(dag_pool_workers)   # P1 Phase 3: one bounded pool for every request
        self._warmup = None

    def attach(self) -> None:
        """Hook into the engine: sub-organizers, the token minimizer, every agent, MiniZenith."""
        e = self.engine
        for org in [e.organizer, *e.pool.members]:
            org.dynamic_verse = self
        if self.compress_history:
            e.minimizer.summarizer = self.compressor.summarize
        e.runtime.communicator = self.communicator
        e.runtime.sync()
        if getattr(e, "ad", None) is not None:
            e.ad.mini_zenith.listeners.append(self.state_syncer.on_spawn)

    def start(self) -> None:
        """The Dynamic Verse runs inline on each request; at boot it only loads the NLI model in the background."""
        if self.hallucination.enabled and self._warmup is None:
            import threading
            self._warmup = threading.Thread(target=self.hallucination.model, name="nli-warmup", daemon=True)
            self._warmup.start()

    def stop(self) -> None:
        pass

    @property
    def agents(self) -> Dict[str, Any]:
        return {"intent_classifier": self.intents, "semantic_router_v2": self.router_v2,
                "fallback_router": self.fallback, "time_traveler": self.time_traveler,
                "context_compressor": self.compressor, "state_syncer": self.state_syncer,
                "hallucination_checker": self.hallucination, "task_prioritizer": self.prioritizer,
                "cross_agent_communicator": self.communicator, "result_synthesizer": self.synthesizer}

    def status(self) -> Dict[str, Any]:
        return {"actions_logged": self.log.count,
                "agents": {n: {"group": a.group, **a.status()} for n, a in self.agents.items()}}
