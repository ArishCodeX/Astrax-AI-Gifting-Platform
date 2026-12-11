"""
EdgeSI engine: one object that owns every layer of the architecture.

Part 1 wires: embedder -> cached vector layer -> semantic router.
Part 2 adds: model layer (LLM) -> token minimizer -> sub-agents -> Organizer.
Part 3 adds: product store, tools (OR-Tools, ESG) and per-agent CRAG loops.
Part 4 adds: Treewinder bot + hash-chained ledger, and the Organizer's global CRAG.
Part 5 adds: Antibot, JWT auth + roles, rate limits and the tool sandbox.
Part 6 adds: secondary cached organizer, LLM concurrency guard, 3-lane traffic gate, load monitor,
            a pool of parallel sub-organizers and per-agent mutex locks.
Part 7 adds: DevOpsAgent (self-fixing playbook) + agent controls; deployments logged to the ledger.
Part 8 adds: Human SI edge layer (CEO override queue); every needs_human answer becomes a ticket.
Pyramid Verse adds: Fusion 10-agent swarm + Journe 2.0 shared memory, the Zenith auto-scaler,
the Cyber Triangle Verse (10 security agents, signed internal calls) in front of the traffic gate,
the AD Verse (10 infrastructure agents) running alongside the sub-organizer pool,
and the Dynamic Routing Verse (10 intelligence agents: AurX, MemX, CerX) inside the Organizer pipeline.
Pyramid Verse Part 4 adds: the Pyramid Apex - one live view of all 30 verse agents, Human SI on top,
every ticket attributed to the verse + agent that escalated it.
The API only ever talks to `engine`; main.py / run_server.py boot it.
"""
from __future__ import annotations

import os
import threading
from typing import Any, Dict, Optional

from .agents.base import AgentRuntime
from .agents.catalog import AgentCatalog
from .agents.esg import ESGAgent
from .agents.gifting import GiftingAgent
from .crag.global_crag import GlobalCRAG
from .data.products import ProductStore
from .security.antibot import Antibot
from .security.auth import AuthService, LoginThrottle, TokenService, UserStore
from .security.ratelimit import RateLimiter
from .security.sandbox import Sandbox
from .devops.agent import DevOpsAgent
from .devops.controls import AgentControls
from .human_si.queue import HumanSI
from .fusion.agents import FUSION_CLASSES
from .cyber_verse.orchestrator import CyberVerseOrchestrator
from .ad_verse.orchestrator import ADVerseOrchestrator
from .dynamic_verse.orchestrator import DynamicVerseOrchestrator
from .apex import escalation as apex_escalation
from .apex.apex import PyramidApex
from .organizer.pool import OrganizerPool
from .traffic.agent_locks import AgentLockRegistry
from .traffic.gate import TrafficGate
from .traffic.monitor import TrafficMonitor
from .traffic.secondary_organizer import SecondaryOrganizer
from .traffic.zenith import Zenith
from .treewinder.bot import Treewinder
from .treewinder.ledger import Ledger
from .config import EdgeSIConfig, settings
from .core.embedder import build_embedder
from .core.router import SemanticRouter
from .core.vector_cache import VectorCache
from .llm.base import LLMClient
from .llm.factory import build_llm
from .llm.token_minimizer import TokenMinimizer
from .infra.redis_client import describe as describe_redis, make_redis
from .organizer.memory import SessionMemory
from .storage.business import BusinessStore
from .organizer.organizer import Organizer


class EdgeSIEngine:
    def __init__(self, cfg: Optional[EdgeSIConfig] = None, catalog: Optional[AgentCatalog] = None,
                 llm: Optional[LLMClient] = None):
        self.cfg = cfg or settings
        if self.cfg.persist_cache:
            self.cfg.ensure_dirs()
        self.embedder = build_embedder(self.cfg.embedder_backend, self.cfg.embedding_dim, self.cfg.st_model_name)
        self.cache = VectorCache(
            dim=self.embedder.dim,
            max_entries=self.cfg.cache_max_entries,
            ttl_seconds=self.cfg.cache_ttl_seconds,
            cross_link_threshold=self.cfg.cross_link_threshold,
            persist_dir=self.cfg.data_dir if self.cfg.persist_cache else None,
            name=f"prompt_cache_{self.embedder.name}",
        )
        self.catalog = catalog or AgentCatalog()
        self.router = SemanticRouter(self.embedder, self.cache, self.catalog, self.cfg)

        # ---- Part 2: model layer, token minimizer, sub-agents, Organizer LLM ----
        self.llm = llm or build_llm(self.cfg)
        self.minimizer = TokenMinimizer(
            self.embedder,
            budget=self.cfg.context_token_budget,
            keep_last_turns=self.cfg.keep_last_turns,
            relevance_threshold=self.cfg.history_relevance_threshold,
            max_message_tokens=self.cfg.max_message_tokens,
        )
        self.controls = AgentControls()  # Part 7: live knobs the DevOpsAgent turns
        self.runtime = AgentRuntime(self.catalog, self.llm, self.minimizer, controls=self.controls)
        # P1 Phase 1: conversations live in PostgreSQL (EDGE_SI_DATABASE_URL), else a SQLite file
        # (<data_dir>/app.db) so they survive restarts, else SQLite in memory (tests)
        self.memory = SessionMemory(max_sessions=self.cfg.max_sessions, ttl_s=self.cfg.session_ttl_s,
                                    database_url=self.cfg.effective_database_url())
        # Business layer (gifting platform): requests, proposals, messages - same database, own tables
        self.business = BusinessStore(self.memory.store.db)
        # P1 Phase 2: Redis for distributed locks + rate limits (EDGE_SI_REDIS_URL; fakeredis when unset)
        self.redis = make_redis(self.cfg.redis_url)

        # ---- Part 5 (created early): tool sandbox shared by all tool-using agents ----
        self.sandbox = Sandbox(self.cfg.sandbox_mode, self.cfg.sandbox_timeout_s,
                               memory_mb=self.cfg.sandbox_memory_mb)

        # ---- Part 3: product knowledge base + tool-using agents with their own CRAG loops ----
        self.products = ProductStore(embedder=self.embedder)
        if "gifting_agent" in self.catalog:
            self.runtime.register_class("gifting_agent", GiftingAgent, store=self.products, sandbox=self.sandbox)
        if "esg_agent" in self.catalog:
            self.runtime.register_class("esg_agent", ESGAgent, store=self.products, sandbox=self.sandbox)
        # ---- Fusion engine: six more specialists (10 agents), all sharing the Journe 2.0 memory stack
        for agent_id, cls in FUSION_CLASSES.items():
            if agent_id in self.catalog:
                self.runtime.register_class(agent_id, cls, store=self.products, sandbox=self.sandbox)

        # ---- Part 4: Treewinder ledger + global CRAG, wired into the Organizer ----
        ledger_path = (self.cfg.data_dir / "treewinder_ledger.jsonl") if self.cfg.persist_cache else None
        self.ledger = Ledger(ledger_path)
        self.treewinder = Treewinder(self.ledger, window=self.cfg.treewinder_window,
                                     degraded_below=self.cfg.treewinder_degraded_below)
        catalog_text = " ".join(f"{p.name} {p.price} {p.weight_g} {p.carbon_saved_g} {p.plastic_saved_g}"
                                for p in self.products.all())
        self.global_crag = GlobalCRAG(self.embedder, reference_text=lambda: catalog_text)

        # ---- Part 5: security - Antibot, auth (JWT, roles), rate limits, sandbox events -> ledger ----
        self.antibot = Antibot(self.embedder, block_threshold=self.cfg.antibot_block_threshold,
                               flag_threshold=self.cfg.antibot_flag_threshold)
        data_dir = self.cfg.data_dir if self.cfg.persist_cache else None
        self.users = UserStore(data_dir / "users.json" if data_dir else None)
        generated = self.users.ensure_admin(os.getenv("EDGE_SI_ADMIN_PASSWORD"))
        if generated:
            print(f"[edge_si] created admin account -> username: admin  password: {generated}  "
                  "(set EDGE_SI_ADMIN_PASSWORD to choose your own)")
        self.auth = AuthService(self.users, TokenService(TokenService.load_or_create_secret(data_dir),
                                                         self.cfg.jwt_ttl_minutes), LoginThrottle())
        self.rate_limiter = RateLimiter(self.cfg.rate_limit_per_minute, 60, redis=self.redis,
                                        prefix=self.cfg.redis_prefix)
        self.sandbox.on_event = lambda kind, payload: self.security_event(kind, payload, verdict="BLOCKED")

        # per-agent mutexes (same agent queues, different agents run in parallel) + per-conversation locks
        lk = dict(redis=self.redis, prefix=self.cfg.redis_prefix, lease_s=self.cfg.lock_lease_s)
        self.agent_locks = AgentLockRegistry(self.cfg.agent_lock_timeout_s, self.cfg.agent_locks_enabled,
                                             namespace="agent", **lk)
        self.session_locks = AgentLockRegistry(self.cfg.agent_lock_timeout_s, True, namespace="session", **lk)
        # P0: a conversation a request is using is never evicted; an evicted one frees its lock too
        self.memory.busy = self.session_locks.in_use
        self.memory.on_evict.append(self.session_locks.discard)
        # ---- Pyramid Verse Part 1: Cyber Triangle Verse - 10 security agents + signed internal calls
        c = self.cfg
        self.cyber = CyberVerseOrchestrator(
            embedder=self.embedder, treewinder=self.treewinder, sandbox=self.sandbox,
            rate_per_minute=c.rate_limit_per_minute, data_dir=data_dir,
            system_prompts=lambda: [a.system_prompt() for a in (self.runtime.get(p.id) for p in self.catalog.all()) if a]
            + [self.organizer._system_prompt([p.id for p in self.catalog.all()])],
            security_event=lambda event, payload, user_id="-", verdict="BLOCKED": self.security_event(
                event, payload, user_id=user_id, verdict=verdict),
            enforce_internal_tokens=c.internal_tokens_enforced, grant_ttl_s=c.internal_grant_ttl_s,
            tool_ttl_s=c.internal_tool_ttl_s, firewall_strikes=c.firewall_strikes,
            firewall_window_s=c.firewall_window_s, firewall_block_s=c.firewall_block_s,
            anomaly_window_s=c.anomaly_window_s, anomaly_flag_requests=c.anomaly_flag_requests,
            anomaly_block_requests=c.anomaly_block_requests, guardian_cpu_pct=c.guardian_cpu_pct,
            trust_baseline=c.trust_baseline, redis=self.redis, redis_prefix=c.redis_prefix)
        self.mesh = self.cyber.mesh if c.cyber_enabled else None
        self.runtime.mesh = self.mesh
        self.runtime.sync()

        # ---- Part 8: Human SI edge layer - the CEO's override queue (rebuilt from the ledger on restart)
        self.human_si = HumanSI(self.treewinder, self.products, self.memory,
                                four_eyes_inr=self.cfg.four_eyes_threshold_inr)
        self.organizer = Organizer(self.router, self.runtime, self.catalog, self.llm, self.minimizer,
                                   self.memory, self.cfg, treewinder=self.treewinder, global_crag=self.global_crag,
                                   antibot=self.antibot, agent_locks=self.agent_locks,
                                   session_locks=self.session_locks, name="primary-organizer",
                                   human_si=self.human_si, mesh=self.mesh)

        # ---- Part 6: tri-traffic - secondary cached organizer, traffic gate, load monitor ----
        self.secondary = SecondaryOrganizer(self.organizer, self.embedder, self.cfg.response_cache_threshold,
                                            self.cfg.response_cache_ttl_s)
        self.pool = OrganizerPool(self.organizer, self.cfg.organizer_pool_size)
        self.gate = TrafficGate(self.cfg.organizer_pool_size, self.cfg.gate_slow_queue_max, self.cfg.gate_slow_wait_s)
        self.monitor = TrafficMonitor()

        # ---- Part 7: DevOps self-fixing agent (background monitor started by the API server) ----
        self.devops = DevOpsAgent(self.treewinder, self.controls, self.cfg.devops_threshold,
                                  self.cfg.devops_recover_threshold, self.cfg.devops_min_samples,
                                  self.cfg.devops_lockout_s, self.cfg.devops_interval_s,
                                  self.cfg.devops_circuit_breaker)

        # ---- Pyramid Verse: Zenith auto-scaler (big scale-ups wait for the CEO in Human SI)
        self._build_zenith()
        c = self.cfg

        # ---- Pyramid Verse Part 2: AD Verse - 10 infrastructure agents alongside the sub-organizer pool
        self._build_ad_verse()

        # ---- Pyramid Verse Part 3: Dynamic Routing Verse - routing, memory and execution intelligence
        self.dynamic = DynamicVerseOrchestrator(
            self, fallback_threshold=c.fallback_threshold, fallback_probe_s=c.fallback_probe_s,
            clarify_margin=c.clarify_margin, clarify_max_confidence=c.clarify_max_confidence,
            time_travel_versions=c.time_travel_versions, compress_history=c.compress_history,
            intent_route_threshold=c.intent_route_threshold, intent_llm_threshold=c.intent_llm_threshold,
            dag_max_parallel=c.dag_max_parallel, nli_enabled=c.nli_enabled, nli_model=c.nli_model,
            dag_pool_workers=c.dag_pool_workers)
        if c.dynamic_enabled:
            self.dynamic.attach()

        # P0: evicting a conversation frees every copy of it (TimeTraveler versions, last good checkpoint)
        self.memory.on_evict.append(self.dynamic.time_traveler.forget)
        self.memory.on_evict.append(self.ad.reconciler.forget)

        # ---- Pyramid Verse Part 4: the Apex - one view of all 30 verse agents, Human SI on top
        self.apex = PyramidApex(self)
        self.cyber.escalate = self._cyber_escalate

    def _build_ad_verse(self) -> None:
        c = self.cfg
        self.ad = ADVerseOrchestrator(
            self, interval_s=c.ad_interval_s, mini_zenith_wait_ms=c.mini_zenith_wait_ms,
            mini_zenith_max_dups=c.mini_zenith_max_dups, mini_zenith_idle_s=c.mini_zenith_idle_s,
            journe_max_keys=c.journe_max_keys, cpu_throttle_pct=c.cpu_throttle_pct, cpu_restore_pct=c.cpu_restore_pct,
            cache_max_age_s=c.cache_max_age_s, cache_zero_hit_grace_s=c.cache_zero_hit_grace_s,
            cache_prune_interval_s=c.cache_prune_interval_s, db_shards=c.db_shards,
            replica_timeout_s=c.replica_heartbeat_timeout_s, hung_s=c.flourish_hung_s)
        hook = self.ad if c.ad_enabled else None
        for org in [self.organizer, *self.pool.members]:   # clones made later copy the primary's hook
            org.ad_verse = hook

    def _build_zenith(self) -> None:
        c = self.cfg
        self.zenith = Zenith(self.pool, self.gate, self.treewinder, self.human_si, base_size=c.organizer_pool_size,
                             max_pool=c.zenith_max_pool, auto_max=c.zenith_auto_max, step=c.zenith_step,
                             heat_ratio=c.zenith_heat_ratio, calm_ratio=c.zenith_calm_ratio,
                             cooldown_s=c.zenith_cooldown_s, interval_s=c.zenith_interval_s,
                             max_replicas=c.zenith_max_replicas, approval_ttl_s=c.zenith_approval_ttl_s)

    def set_llm(self, llm: LLMClient) -> None:
        """Swap the model layer everywhere (primary organizer, every sub-organizer, every agent)."""
        self.llm = llm
        self.runtime.llm = llm
        self.runtime.sync()
        for org in [self.organizer, *self.pool.members]:
            org.llm = llm
        if getattr(self, "ad", None) is not None:
            self.ad.mini_zenith.refresh()

    def boot_report(self) -> Dict[str, Any]:
        """One line per layer, printed when the server starts."""
        ledger_ok = self.ledger.verify()
        return {
            "1 routing": f"{self.embedder.name} embedder, {len(self.cache)} cached prompts, {len(self.catalog.all())} agents",
            "2 model layer": f"{self.llm.provider}:{self.llm.model}, token budget {self.cfg.context_token_budget}",
            "3 agents + CRAG": f"{len(self.catalog.all())}-agent Fusion swarm, {len(self.products)} products, "
                               "OR-Tools, Journe 2.0 shared memory",
            "4 treewinder": f"{len(self.ledger)} ledger blocks, chain {'valid' if ledger_ok.valid else 'BROKEN'}"
                            f"{', HMAC-signed' if self.ledger.signed else ''}",
            "5 security": f"auth {'on' if self.cfg.auth_enabled else 'OFF'}, antibot on, sandbox {self.cfg.sandbox_mode}, "
                          f"Cyber Verse {'on (10 agents, signed internal calls)' if self.cfg.cyber_enabled else 'off'}",
            "6 traffic": f"{self.pool.size} sub-organizers, Zenith "
                         f"{'on' if self.cfg.zenith_enabled else 'off'} (auto to {self.cfg.zenith_auto_max}, "
                         f"CEO approval to {self.cfg.zenith_max_pool}), AD Verse "
                         f"{'on (10 infrastructure agents)' if self.cfg.ad_enabled else 'off'}, Dynamic Verse "
                         f"{'on (10 routing/memory/execution agents)' if self.cfg.dynamic_enabled else 'off'}",
            "7 devops": f"self-fix monitor {'on' if self.cfg.devops_enabled else 'off'} "
                        f"(every {self.cfg.devops_interval_s:.0f}s, threshold {self.cfg.devops_threshold:.0%})",
            "8 human SI": f"{self.human_si.stats()['open']} open tickets",
        }

    def infra_status(self) -> Dict[str, Any]:
        """P1 distributed-state backends: where conversations, locks, rate limits and DAG threads live."""
        return {
            "database": self.memory.backend(),
            "redis": describe_redis(self.redis),
            "agent_locks": self.agent_locks.describe(),
            "session_locks": self.session_locks.describe(),
            "rate_limits": "redis sliding window" if self.redis is not None else "in-process",
            "dag_pool": self.dynamic.dag_pool.status(),
            "tables": self.memory.store.row_counts(),
            "memory": dict(self.memory.stats),
        }

    def infra_line(self) -> str:
        p = self.dynamic.dag_pool
        return (f"infra: state in {self.memory.backend()}, locks + rate limits in {describe_redis(self.redis)}, "
                f"DAG pool {p.max_workers} shared threads")

    # ------------------------------------------------------------- boot / shutdown
    def start_verses(self) -> Dict[str, bool]:
        """Start every background part: DevOps monitor, Zenith, the Cyber, AD and Dynamic verses."""
        c = self.cfg
        threading.Thread(target=self.sandbox.warm_up, name="sandbox-warmup", daemon=True).start()
        if c.devops_enabled:
            self.devops.start()   # Part 7: self-fixing monitor
        if c.zenith_enabled:
            self.zenith.start()   # Pyramid Verse: auto-scaler
        if c.cyber_enabled:
            self.cyber.start()    # Cyber Verse: SandboxGuardian watches the sandbox workers
        if c.ad_enabled:
            self.ad.start()       # AD Verse: 10 infrastructure agents alongside the sub-organizer pool
        if c.dynamic_enabled:
            self.dynamic.start()  # Dynamic Verse: inline on requests; the NLI model loads in the background
        return {"cyber": c.cyber_enabled, "ad": c.ad_enabled, "dynamic": c.dynamic_enabled}

    def stop_verses(self) -> None:
        for part in (self.dynamic, self.ad, self.cyber, self.zenith, self.devops):
            try:
                part.stop()
            except Exception as exc:   # pragma: no cover - shutdown must reach every part
                print(f"[edge_si] stopping {type(part).__name__} failed: {exc}")
        self.sandbox.close()

    def _cyber_escalate(self, req, response: dict, decision) -> Optional[Dict[str, Any]]:
        """Cyber Verse -> apex: DLP withheld an answer that leaked internal instructions; a human answers instead."""
        res = response.get("result") if isinstance(response.get("result"), dict) else {}
        agent_id = res.get("agent_id") or "-"
        esc = apex_escalation.make("dlp_withheld", agent_id, [decision.reason, f"found: {decision.details.get('found')}"])
        t = self.human_si.enqueue(
            request_id=response.get("request_id") or f"dlp-{req.request_id}", session_id=response.get("session_id") or "-",
            user_id=req.user_id, agent_id=agent_id, prompt=req.prompt,
            ai_answer="[withheld by DLP: the answer repeated internal system instructions]", escalation=esc)
        return {"ticket_id": t.id, "status": t.status, "reason": t.reason, "priority": t.priority, "verse": t.verse,
                "trigger": t.trigger, "detected_by": t.detected_by, "failed_agent": t.failed_agent}

    def security_event(self, event: str, payload: dict, *, user_id: str = "-", verdict: str = "BLOCKED"):
        """Every security event is a tamper-evident 'security' block in the Treewinder ledger."""
        return self.treewinder.record_event("security", {"event": event, "user_id": user_id, **payload},
                                            agent_id="antibot", verdict=verdict)


_engine: Optional[EdgeSIEngine] = None


def get_engine() -> EdgeSIEngine:
    global _engine
    if _engine is None:
        _engine = EdgeSIEngine()
    return _engine
