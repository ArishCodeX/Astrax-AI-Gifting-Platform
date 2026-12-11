"""
ADVerseOrchestrator - the 10 infrastructure agents that run ALONGSIDE the Sub-Organizer pool.

The Cyber Verse is a gate in front of the pipeline; the AD Verse changes how the pipeline runs:

    in every request (hooks in the sub-organizers)
        MiniZenith        picks the least-loaded lane of the agent (original or duplicate)
        StateReconciler   checkpoints Journe 2.0 before the agent runs, rolls back after a crash
        MemoryAllocator   trims the conversation's Journe facts to the limit on commit

    every `interval_s` (background loop, and POST /v1/ad_verse/tick)
        ClaritusCore      health of every verse; logs a change
        MiniZenith        spawns a duplicate for a long queue, retires idle duplicates
        CPUVGovernor      throttles / restores the token budget and LLM window
        CacheOptimizer    prunes the semantic cache (every 5 min)
        MemoryAllocator   sweeps all conversations
        ReplicaManager    heartbeats for Zenith's mock replicas
        FlourishAgent     restarts dead monitors, hung sub-organizers, broken sandbox workers

    on events
        RollbackAgent     DevOps hardening that failed, or a failed deployment -> previous prompt + cache cleared
        DBSharder         shards the catalog at boot; /v1/ad_verse/shards searches one shard

Every action is an `ad_verse` block in the Treewinder ledger.
"""
from __future__ import annotations

import threading
import time
from typing import Any, Dict, List, Optional

from .base import ActionLog
from .claritus import ClaritusCore, MemoryAllocator, RollbackAgent, StateReconciler
from .flourish import FlourishAgent, ReplicaManager
from .mini_zenith import CacheOptimizer, CPUVGovernor, DBSharder, MiniZenith


class ADVerseOrchestrator:
    def __init__(self, engine, *, interval_s: float = 5.0, mini_zenith_wait_ms: float = 500.0,
                 mini_zenith_max_dups: int = 2, mini_zenith_idle_s: float = 120.0, journe_max_keys: int = 50,
                 cpu_throttle_pct: float = 85.0, cpu_restore_pct: float = 70.0, cache_max_age_s: float = 3600.0,
                 cache_zero_hit_grace_s: float = 600.0, cache_prune_interval_s: float = 300.0, db_shards: int = 10,
                 replica_timeout_s: float = 15.0, hung_s: float = 300.0, cpu_reader=None):
        e = engine
        self.engine = e
        self.interval_s = interval_s
        self.log = ActionLog(e.treewinder)
        # ---- Claritus 2.0
        self.claritus = ClaritusCore(self.log, e)
        self.memory_allocator = MemoryAllocator(self.log, e.memory, journe_max_keys, session_locks=e.session_locks)
        self.reconciler = StateReconciler(self.log, self.memory_allocator)
        self.rollback = RollbackAgent(self.log, e.controls, e.cache, e.secondary, e.ledger)
        # ---- Mini Zenith
        self.mini_zenith = MiniZenith(self.log, e.runtime, e.agent_locks, mini_zenith_wait_ms,
                                      mini_zenith_max_dups, mini_zenith_idle_s)
        self.cpu_governor = CPUVGovernor(self.log, e.minimizer, lambda: e.llm, cpu_throttle_pct, cpu_restore_pct,
                                         cpu_reader)
        self.cache_optimizer = CacheOptimizer(self.log, e.cache, cache_max_age_s, cache_zero_hit_grace_s,
                                              cache_prune_interval_s)
        self.db_sharder = DBSharder(self.log, e.products, e.embedder, db_shards)
        # ---- Flourish
        self.flourish = FlourishAgent(self.log, e.pool, e.sandbox, hung_s)
        self.replicas = ReplicaManager(self.log, e.zenith, replica_timeout_s)

        e.devops.listeners.append(self.rollback.on_devops)
        self.flourish.watch("devops", e.devops)
        self.flourish.watch("zenith", e.zenith)
        if e.cfg.cyber_enabled:
            self.flourish.watch("sandbox_guardian", e.cyber.sandbox_guardian)
        self.claritus.extra_verses["ad_verse"] = lambda: {
            "health": "degraded" if self.cpu_governor.throttled else "healthy",
            "llm_throttled": self.cpu_governor.throttled,
            "agent_duplicates": sum(len(d) for d in self.mini_zenith.dups.values()),
            "loop_running": self.running}

        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.ticks = 0
        self.last_tick: Optional[float] = None
        self._tick_lock = threading.Lock()

    @property
    def agents(self) -> Dict[str, Any]:
        return {"claritus_core": self.claritus, "mini_zenith": self.mini_zenith, "flourish": self.flourish,
                "memory_allocator": self.memory_allocator, "cpuv_governor": self.cpu_governor,
                "cache_optimizer": self.cache_optimizer, "db_sharder": self.db_sharder,
                "replica_manager": self.replicas, "state_reconciler": self.reconciler, "rollback_agent": self.rollback}

    # ------------------------------------------------------------------ loop
    def tick(self, force_cache: bool = False) -> List[Dict[str, Any]]:
        """One pass of every periodic agent. Returns the actions taken."""
        with self._tick_lock:
            actions: List[Dict[str, Any]] = []
            order = [self.cpu_governor, self.mini_zenith, self.memory_allocator, self.replicas, self.flourish,
                     self.cache_optimizer, self.claritus]
            for agent in order:
                try:
                    if agent is self.cache_optimizer and force_cache:
                        e = agent.prune()
                        actions += [e] if e else []
                    else:
                        actions += agent.tick()
                except Exception as exc:   # one agent's bug must never stop the others
                    actions.append(self.log.write(agent.name, "agent_error", f"{agent.name} failed: {exc}", "ERROR"))
            self.ticks += 1
            self.last_tick = time.time()
            return actions

    @property
    def running(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def start(self) -> None:
        if self.running:
            return
        self._stop.clear()
        self.db_sharder.build()          # logged once per boot
        self.claritus.tick()             # baseline health (no block on the first pass)

        def loop():
            while not self._stop.wait(self.interval_s):
                try:
                    self.tick()
                except Exception as exc:  # pragma: no cover
                    print(f"[edge_si] ad verse tick failed: {exc}")

        self._thread = threading.Thread(target=loop, name="ad-verse", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def status(self) -> Dict[str, Any]:
        return {"loop_running": self.running, "interval_s": self.interval_s, "ticks": self.ticks,
                "last_tick": self.last_tick, "actions_logged": self.log.count,
                "agents": {n: {"group": a.group, **a.status()} for n, a in self.agents.items()}}
