"""
Organizer LLM - the supervisor of the Edge SI swarm (notebook page 2).

    prompt
      -> Semantic Router (Part 1)
           kv_cache hit, or hybrid match with high confidence
               -> FAST PATH: no Organizer LLM call at all (zero tokens spent on routing)
           low confidence / escalate
               -> ORGANIZER LLM: sees only the top-k candidate agents (token minimizing),
                  plus compressed chat history, and returns strict JSON
                  {agent_id, task, reasoning, confidence, plan}
               -> if no agent fits but the session has a previous agent, treat it as a follow-up
               -> its decision is written back into the cached vector layer, so the
                  next similar prompt becomes a cache hit (self-improving routing)
      -> dispatch the task to the chosen sub-agent
      -> store the turn in session memory
      -> return result + trace (the trace feeds the Treewinder ledger in Part 4)
"""
from __future__ import annotations

import contextvars
import copy
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional

from ..agents.base import AgentResult, AgentRuntime
from ..agents.catalog import ORGANIZER_ID, AgentCatalog
from ..config import EdgeSIConfig
from ..core.router import RouteDecision, SemanticRouter
from ..apex import escalation as apex_escalation
from ..crag.global_crag import GlobalCRAG
from ..dynamic_verse import cerx as _cerx
from ..llm.base import LLMClient, LLMError
from ..llm.token_minimizer import TokenMinimizer
from ..security.antibot import Antibot
from ..traffic.agent_locks import AgentLockRegistry
from ..treewinder.bot import Treewinder
from .memory import SessionMemory


@dataclass
class OrganizerDecision:
    agent_id: str
    task: str
    reasoning: str
    confidence: float
    plan: List[str]
    llm_called: bool
    path: str  # "fast_path" | "organizer_llm" | "organizer_fallback" | "clarify"
    tokens: Dict[str, Any] = field(default_factory=dict)


@dataclass
class OrganizerResult:
    request_id: str
    session_id: str
    route: Dict[str, Any]
    decision: Dict[str, Any]
    result: Optional[Dict[str, Any]]
    answer: str
    trace: List[Dict[str, Any]]
    crag: Dict[str, Any]
    global_crag: Optional[Dict[str, Any]]
    needs_human: bool
    ledger: Optional[Dict[str, Any]]
    total_latency_ms: float
    tokens: Dict[str, int]
    security: Dict[str, Any] = field(default_factory=lambda: {"verdict": "NOT_SCANNED"})
    blocked: bool = False
    cacheable: bool = False  # Part 6: safe to reuse for other users via the secondary cached organizer
    lane: str = "standard"
    sub_organizer: str = ""
    agent_lock_wait_ms: float = 0.0
    human_si: Optional[Dict[str, Any]] = None  # Part 8: ticket in the CEO's Human SI queue


class Organizer:
    def __init__(self, router: SemanticRouter, runtime: AgentRuntime, catalog: AgentCatalog, llm: LLMClient,
                 minimizer: TokenMinimizer, memory: SessionMemory, cfg: EdgeSIConfig,
                 treewinder: Optional[Treewinder] = None, global_crag: Optional[GlobalCRAG] = None,
                 antibot: Optional[Antibot] = None, agent_locks: Optional[AgentLockRegistry] = None,
                 session_locks: Optional[AgentLockRegistry] = None, name: str = "organizer",
                 human_si=None, mesh=None):
        self.router = router
        self.runtime = runtime
        self.catalog = catalog
        self.llm = llm
        self.minimizer = minimizer
        self.memory = memory
        self.cfg = cfg
        self.treewinder = treewinder
        self.global_crag = global_crag
        self.antibot = antibot
        self.name = name
        self.human_si = human_si
        self.mesh = mesh   # Cyber Verse: signed grant for every sub-organizer -> agent call
        self.ad_verse = None  # AD Verse: MiniZenith lanes, StateReconciler checkpoints, MemoryAllocator
        self.dynamic_verse = None  # Dynamic Routing Verse: intents, time travel, DAG, fallback, synthesis
        self.agent_locks = agent_locks or AgentLockRegistry(enabled=False)
        self.session_locks = session_locks or AgentLockRegistry(enabled=False)

    def _grant(self, agent_id: str, request_id: str):
        if self.mesh is None:
            from contextlib import nullcontext
            return nullcontext()
        return self.mesh.grant(self.name, agent_id, request_id)

    def clone(self, name: str) -> "Organizer":
        """A sub-organizer: same shared layers (router, cache, agents, memory, ledger, locks), own identity.
        Organizer holds no per-request state, so clones can run in parallel threads safely."""
        c = copy.copy(self)
        c.name = name
        return c

    # ----------------------------------------------------------- prompting
    def _system_prompt(self, candidate_ids: List[str]) -> str:
        lines = []
        for aid in candidate_ids:
            a = self.catalog.get(aid)
            if a:
                lines.append(f"- {a.id}: {a.description}")
        agents = "\n".join(lines)
        return (
            "You are the Organizer LLM of the Edge SI agentic system. Pick exactly ONE sub-agent for the "
            "user's latest request and rewrite the request as a short, self-contained task for it.\n"
            f"Available agents:\n{agents}\n"
            '- none: use only if no agent fits; then ask the user a clarifying question in "task".\n'
            "Reply with JSON only, no prose:\n"
            '{"agent_id": "<id>", "task": "<task>", "reasoning": "<one sentence>", '
            '"confidence": <0..1>, "plan": ["<step>", "..."]}'
        )

    def _candidate_ids(self, route: RouteDecision) -> List[str]:
        ids = [c.agent_id for c in route.candidates][: self.cfg.organizer_top_k_agents]
        return ids or [a.id for a in self.catalog.all()]

    # ------------------------------------------------------------- decide
    def decide(self, prompt: str, route: RouteDecision, history, last_agent: Optional[str] = None) -> OrganizerDecision:
        fast = route.source == "kv_cache" or (
            route.source in ("hybrid", "corrected") and route.confidence >= self.cfg.organizer_fast_path_confidence
        )
        if fast and route.agent_id != ORGANIZER_ID:
            return OrganizerDecision(route.agent_id, prompt, f"router {route.source} (confidence {route.confidence})",
                                     route.confidence, [f"send task to {route.agent_id}"], False, "fast_path")

        candidates = self._candidate_ids(route)
        ctx = self.minimizer.compress(self._system_prompt(candidates), history, prompt)
        tokens: Dict[str, Any] = {"context": ctx.stats()}
        try:
            resp = self.llm.chat(ctx.messages, json_mode=True, temperature=0.0, max_tokens=300)
            tokens.update(prompt_tokens=resp.prompt_tokens, completion_tokens=resp.completion_tokens,
                          provider=resp.provider, model=resp.model, used_fallback="fallback_reason" in resp.raw)
            data = resp.json()
        except LLMError as exc:
            data = {"error": str(exc)}

        agent_id = str(data.get("agent_id", "")).strip()
        task = str(data.get("task") or prompt).strip()
        try:
            conf = float(data.get("confidence", 0.5))
        except (TypeError, ValueError):
            conf = 0.5
        plan = data.get("plan") if isinstance(data.get("plan"), list) else []

        if agent_id in self.catalog:
            decision = OrganizerDecision(agent_id, task, str(data.get("reasoning", "")), conf,
                                         [str(s) for s in plan], True, "organizer_llm", tokens)
            # write the LLM's decision back into the cached layer -> next time it's a cache hit
            if route.cache_entry_id:
                self.router.correct_route(route.cache_entry_id, agent_id, "organizer_llm")
            return decision

        # LLM said "none", hallucinated an agent, or failed: fall back to the router's best guess
        best = route.candidates[0] if route.candidates else None
        if best and route.source != "escalate" and agent_id != "none":
            return OrganizerDecision(best.agent_id, prompt,
                                     f"organizer output unusable ({data.get('error') or agent_id!r}); used router's best match",
                                     best.total, [f"send task to {best.agent_id}"], True, "organizer_fallback", tokens)
        # follow-up in an ongoing conversation ("swap the bottle for a steel one"): stay with the last agent
        if last_agent and last_agent in self.catalog:
            if route.cache_entry_id:
                self.router.correct_route(route.cache_entry_id, last_agent, "session_continuation")
            return OrganizerDecision(last_agent, prompt, "follow-up to the previous turn; continuing with the same agent",
                                     0.5, [f"send follow-up to {last_agent}"], True, "session_continuation", tokens)
        question = task if agent_id == "none" and task != prompt else (
            "Could you tell me a bit more? I can build gift hampers, calculate ESG impact, "
            "process employee CSVs and greeting cards, or prepare quotations.")
        return OrganizerDecision("none", question, "no agent fits this request", 0.0,
                                 ["ask the user to clarify"], True, "clarify", tokens)

    def _cacheable(self, result: Optional[AgentResult], global_verdict: Optional[Dict[str, Any]],
                   needs_human: bool, history, security: Dict[str, Any]) -> bool:
        """Only self-contained, fully verified, non-personal answers may be served to other users."""
        if result is None or needs_human or security.get("verdict") not in ("CLEAN", "NOT_SCANNED"):
            return False
        if global_verdict is not None and global_verdict.get("verdict") != "PASS":
            return False
        profile = self.catalog.get(result.agent_id)
        if profile is None or profile.sensitivity == "pii":
            return False
        if result.used_fallback and not result.trace:  # an LLM-only answer produced by the offline stand-in
            return False
        if result.trace and not result.data.get("crag_passed", False):
            return False
        return bool(result.data.get("context_free")) or (not history and not result.trace)

    @staticmethod
    def _crag_summary(result: Optional[AgentResult]) -> Dict[str, Any]:
        if not result or not result.trace:
            return {"evaluated": False}
        final = [e for e in result.trace if e["stage"] == "tool_output"]
        return {
            "evaluated": True,
            "agent_id": result.agent_id,
            "final_verdict": final[-1]["verdict"] if final else result.trace[-1]["verdict"],
            "evaluations": len(result.trace),
            "corrections": sum(e["verdict"] == "FAIL" for e in result.trace),
        }

    # ------------------------------------------------------------- handle
    def handle(self, prompt: str, session_id: Optional[str] = None, user_id: str = "anonymous") -> OrganizerResult:
        """Thread-safe entry point. Two requests in the SAME conversation run one after the other
        (they share session state); different conversations run in parallel."""
        session_id = session_id or uuid.uuid4().hex[:12]
        with self.session_locks.hold(session_id, holder=self.name):
            # P1: the session lock is distributed (Redis), so only this worker touches the conversation now;
            # pick up a newer Journe version another worker saved, and save ours before letting go.
            self.memory.refresh(session_id)
            out = None
            try:
                out = self._handle(prompt, session_id, user_id)
                if self.dynamic_verse is not None and not out.blocked:
                    # TimeTraveler keeps a version of Journe 2.0 after every turn that changed it (in the DB)
                    self.dynamic_verse.time_traveler.snapshot(session_id, self.memory.state(session_id),
                                                              out.request_id)
                return out
            finally:
                self.memory.commit(session_id, out.request_id if out is not None else "-")

    def _handle(self, prompt: str, session_id: str, user_id: str) -> OrganizerResult:
        t0 = time.perf_counter()
        request_id = uuid.uuid4().hex[:12]
        lock_wait_ms = 0.0
        history = self.memory.history(session_id)
        trace: List[Dict[str, Any]] = []

        def log(step: str, **info: Any) -> None:
            trace.append({"step": step, "t_ms": round((time.perf_counter() - t0) * 1000, 2), **info})

        # ---- Part 5: Antibot scans the prompt BEFORE the router (no cache poisoning, no agent exposure)
        security: Dict[str, Any] = {"verdict": "NOT_SCANNED"}
        if self.antibot is not None:
            scan = self.antibot.scan(prompt)
            security = scan.to_dict()
            log("antibot", verdict=scan.verdict, risk=scan.risk, categories=scan.categories)
            if scan.verdict != "CLEAN" and self.treewinder is not None:
                blk = self.treewinder.record_event(
                    "security", {"event": "prompt_injection" if scan.blocked else "suspicious_prompt",
                                 "user_id": user_id, "risk": scan.risk, "categories": scan.categories,
                                 "matches": scan.matches, "notes": scan.notes,
                                 "prompt_preview": self.antibot.sanitise(prompt)[:160]},
                    request_id=request_id, session_id=session_id, agent_id="antibot", verdict=scan.verdict)
                security["ledger_block"] = {"index": blk.index, "hash": blk.hash}
            if scan.blocked:
                return OrganizerResult(
                    request_id=request_id, session_id=session_id, route={}, decision={"path": "blocked"},
                    result=None, answer="Request blocked by Antibot: it looks like a prompt-injection or abuse "
                    "attempt. This event has been logged.", trace=trace, crag={"evaluated": False},
                    global_crag=None, needs_human=False, ledger=None,
                    total_latency_ms=round((time.perf_counter() - t0) * 1000, 2), tokens={"total": 0},
                    security=security, blocked=True)
            prompt = scan.sanitized_prompt or prompt
        # ---- Dynamic Verse (AurX): intent first, then time travel / multi-agent DAG before the router
        dv = self.dynamic_verse
        intents = None
        if dv is not None:
            intents = dv.intents.classify(prompt, request_id)
            travel = dv.time_traveler.handle(prompt, session_id, self.memory.state(session_id), request_id)
            if travel is not None:
                log("intent", **intents.to_dict())
                log("time_traveler", **{k: v for k, v in travel.items() if k != "answer"})
                decision = OrganizerDecision("none", prompt, "time travel: restored an earlier Journe checkpoint", 1.0,
                                             ["restore checkpoint"], False, "time_travel")
                return self._finish(request_id, session_id, user_id, prompt, None, decision, None, travel["answer"],
                                    trace, None, False, security, history, t0, 0.0, None)
            plan = dv.prioritizer.plan(prompt, intents)
            if plan is not None:
                log("intent", **intents.to_dict())
                return self._run_dag(plan, prompt, session_id, user_id, request_id, history, security, log, trace, t0)

        route = self.router.route(prompt, user_id=user_id)
        log("router", agent_id=route.agent_id, source=route.source, confidence=route.confidence,
            latency_ms=route.latency_ms, **({"intent": intents.to_dict()} if intents is not None else {}))

        decision = self._intent_decision(intents, route, prompt) if intents is not None else None
        if decision is None:
            decision = self.decide(prompt, route, history, self.memory.last_agent(session_id))
        if dv is not None:
            # SemanticRouterV2: a highly ambiguous prompt gets a clarifying question instead of a guess
            q = dv.router_v2.clarify(prompt, route, decision, intents, history, request_id, session_id)
            if q is not None:
                decision = OrganizerDecision("none", q, "ambiguous request: asked the user instead of guessing",
                                             0.0, ["ask a clarifying question"], decision.llm_called, "clarify_v2",
                                             decision.tokens)
        log("organizer", agent_id=decision.agent_id, path=decision.path, llm_called=decision.llm_called,
            reasoning=decision.reasoning)

        result: Optional[AgentResult] = None
        global_verdict: Optional[Dict[str, Any]] = None
        needs_human = False
        lock_wait_ms = 0.0
        fallback_to_human = False
        if decision.agent_id == "none":
            answer = decision.task
        else:
            agent_id = decision.agent_id
            if dv is not None:
                # FallbackRouter: an agent that failed 3 times in a row hands over to its backup agent; with no
                # backup it still runs (DevOps needs the evidence) but a failure goes straight to Human SI
                fb = dv.fallback.redirect(agent_id, request_id, session_id)
                if fb is not None:
                    log("fallback_router", **fb)
                    if fb["to"] == "human_si":
                        fallback_to_human = True
                    else:
                        agent_id = fb["to"]
            result, answer, global_verdict, needs_human, lock_wait_ms = self._execute(
                agent_id, decision.task, prompt, history, session_id, request_id, log, trace, t0, intents)
            if fallback_to_human and dv.fallback.is_agent_failure(result):
                needs_human = True

        # ---- Part 8: needs_human -> ticket in the Human SI (CEO) queue; the buyer is told where it went
        ticket_info: Optional[Dict[str, Any]] = None
        if needs_human and self.human_si is not None and result is not None:
            try:
                # Pyramid Apex: which verse escalated this, which verse agent caught it, which agent failed
                esc = apex_escalation.from_pipeline(
                    result.agent_id, trace, result.data, global_verdict, self._crag_summary(result),
                    fallback_to_human=fallback_to_human and dv is not None and dv.fallback.is_agent_failure(result))
                ticket = self.human_si.enqueue(
                    request_id=request_id, session_id=session_id, user_id=user_id, agent_id=result.agent_id,
                    prompt=prompt, ai_answer=answer, agent_data=result.data, global_crag=global_verdict,
                    crag=self._crag_summary(result), escalation=esc)
                ticket_info = {"ticket_id": ticket.id, "status": ticket.status, "reason": ticket.reason,
                               "priority": ticket.priority, "verse": ticket.verse, "trigger": ticket.trigger,
                               "detected_by": ticket.detected_by, "failed_agent": ticket.failed_agent}
                answer += (f" Your request is with our team (Human SI ticket {ticket.id}); "
                           "you'll see their answer in this conversation.")
                log("human_si", **ticket_info)
            except Exception as exc:  # a full queue must never break the reply
                log("human_si", error=str(exc))

        return self._finish(request_id, session_id, user_id, prompt, route, decision, result, answer, trace,
                            global_verdict, needs_human, security, history, t0, lock_wait_ms, ticket_info)

    def _intent_decision(self, intents, route: RouteDecision, prompt: str) -> Optional[OrganizerDecision]:
        """AurX two-tier intent: tier 1 (embedding >= 0.75) routes instantly; tier 2 (the LLM classified it) is
        used instead of a second Organizer LLM call, unless the router already has a confident, different route."""
        if intents.multi_task or self.cfg.organizer_fast_path_confidence >= 0.95:
            return None  # an operator who raises the fast-path bar this high is forcing the Organizer LLM
        router_fast = route.source == "kv_cache" or (
            route.source in ("hybrid", "corrected") and route.confidence >= self.cfg.organizer_fast_path_confidence)
        if intents.tier == "pending" and not router_fast and self.dynamic_verse is not None:
            intents = self.dynamic_verse.intents.resolve(intents)          # tier 2 only when it's needed
        if not intents.primary or intents.primary not in self.catalog:
            return None
        if intents.tier == "embedding":
            # tier 1 routes instantly; it obeys the same fast-path bar as the router (an operator can force the LLM)
            if intents.score < self.cfg.organizer_fast_path_confidence or (router_fast and route.agent_id == intents.primary):
                return None
            path = "intent_fast_path"
        elif intents.tier == "llm":
            if router_fast and route.agent_id != intents.primary:
                return None
            path = "intent_llm"
        else:
            return None
        if route.cache_entry_id and route.agent_id != intents.primary:
            self.router.correct_route(route.cache_entry_id, intents.primary, f"intent_{intents.tier}")
        return OrganizerDecision(intents.primary, prompt, f"zero-shot intent via {intents.tier} "
                                 f"(similarity {intents.score:.2f})", round(intents.score, 4),
                                 [f"send task to {intents.primary}"], intents.tier == "llm", path)

    # ------------------------------------------------------------- one agent
    def _execute(self, agent_id: str, task: str, prompt: str, history, session_id: str, request_id: str, log,
                 trace: List[Dict[str, Any]], t0: float, intents=None, state: Optional[Dict[str, Any]] = None):
        """Run one agent: per-agent lock (MiniZenith lane), signed grant, Journe checkpoint, agent CRAG,
        HallucinationChecker, global CRAG. Returns (result, answer, global_verdict, needs_human, lock_wait_ms)."""
        result: Optional[AgentResult] = None
        global_verdict: Optional[Dict[str, Any]] = None
        needs_human = False
        lock_wait_ms = 0.0
        agent = self.runtime.get(agent_id)
        if agent is None:  # should not happen; defensive
            return None, f"Agent '{agent_id}' is not available.", None, False, 0.0
        dv = self.dynamic_verse
        # ---- Part 6+: per-agent mutex. Same agent -> queue (FIFO); different agents -> fully parallel.
        # AD Verse MiniZenith: a queued agent may have isolated duplicates; take the least-loaded lane.
        ad = self.ad_verse
        lane, agent = ad.mini_zenith.lane(agent_id, agent) if ad else (agent_id, agent)
        with self.agent_locks.hold(lane, request_id, self.name) as lock_wait_ms:
            if ad:
                ad.mini_zenith.observe(agent_id, lock_wait_ms, lane)
            log("agent_lock", agent_id=agent_id, sub_organizer=self.name, waited_ms=lock_wait_ms, lane=lane)
            branch = state is not None           # a parallel DAG node works on its own deep copy of Journe 2.0
            if state is None:
                state = self.memory.state(session_id)
            if dv is not None and lane != agent_id:
                # StateSyncer: the duplicate works on the very same Journe 2.0 state as the original
                log("state_syncer", **dv.state_syncer.bind(agent_id, lane, agent, session_id, state, request_id,
                                                           expected=state if branch else None))
            # AD Verse StateReconciler: checkpoint Journe 2.0; a crash half-way rolls it back
            txn = ad.reconciler.begin(session_id, state, agent_id, request_id) if ad else None
            try:
                with self._grant(agent_id, request_id):
                    result = agent.run(task, history, state)
                self.memory.set_last_agent(session_id, result.agent_id)
                answer = result.output
                log("agent", agent_id=result.agent_id, provider=result.provider, model=result.model,
                    used_fallback=result.used_fallback, latency_ms=result.latency_ms,
                    context=result.context_stats)
                trace.extend(result.trace)  # per-agent CRAG Pass/Fail entries -> Treewinder ledger

                # ---- Dynamic Verse CerX: HallucinationChecker, the safety net before global CRAG
                hc = None
                if dv is not None:
                    hc = dv.hallucination.check(prompt, task, result, intents, request_id, session_id)
                    log("hallucination_checker", **hc)

                # ---- Part 4: global CRAG (Organizer-level check of the final answer)
                if self.global_crag is not None:
                    holder = {"result": result}

                    def rerun(extra: str):
                        with self._grant(agent_id, request_id):
                            r = agent.run(task + extra, history, state)
                        holder["result"] = r
                        return r.output, r.trace, r.data

                    profile = self.catalog.get(result.agent_id)
                    gv = self.global_crag.evaluate(
                        prompt=prompt, answer=answer, agent_id=result.agent_id, agent_trace=result.trace,
                        agent_data=result.data, history_text=" ".join(m.content for m in history[-6:]),
                        sensitivity=profile.sensitivity if profile else "standard",
                        health=self.treewinder.agent_health(result.agent_id) if self.treewinder else None,
                        rerun=rerun,
                    )
                    if gv.reran_agent:
                        prev_tokens = (result.prompt_tokens, result.completion_tokens)
                        result = holder["result"]
                        result.prompt_tokens += prev_tokens[0]
                        result.completion_tokens += prev_tokens[1]
                        trace.extend(result.trace)
                    answer = gv.answer
                    global_verdict = gv.to_dict()
                    needs_human = "flagged for human review" in gv.actions or bool(result.data.get("needs_human"))
                    trace.append({**global_verdict, "t_ms": round((time.perf_counter() - t0) * 1000, 2)})
                if hc is not None and hc["verdict"] == "UNSUPPORTED":
                    needs_human = True
            except BaseException as exc:
                if txn is not None:
                    txn.rollback(f"agent raised {type(exc).__name__}: {exc}")
                if dv is not None:
                    dv.fallback.record(agent_id, failed=True, reason=f"{type(exc).__name__}: {exc}")
                raise
            if txn is not None:
                rec = txn.finish(result)
                if rec:
                    log("state_reconciler", **rec)
        if dv is not None:
            dv.fallback.record(agent_id, failed=dv.fallback.is_agent_failure(result), result=result)
        return result, answer, global_verdict, needs_human, lock_wait_ms

    # ---------------------------------------------------- multi-agent DAG
    def _run_dag(self, plan, prompt: str, session_id: str, user_id: str, request_id: str, history, security,
                 log, trace, t0) -> OrganizerResult:
        """TaskPrioritizer: run the DAG level by level (dependencies first). Independent nodes of one level run
        in parallel threads, each on a deep copy of Journe 2.0; their writes are merged back under a lock.
        ResultSynthesizer merges the answers."""
        dv = self.dynamic_verse
        log("task_prioritizer", nodes=plan.nodes, edges=plan.edges, order=plan.order, levels=plan.levels,
            max_parallel=dv.dag_max_parallel)
        outcomes: List[Dict[str, Any]] = []
        failed: set = set()
        results: List[AgentResult] = []
        verdicts: List[Dict[str, Any]] = []
        needs_human = False
        escalated: List[tuple] = []          # (agent_id, result, global verdict) of nodes that need a human
        wait_total = 0.0
        level_info: List[Dict[str, Any]] = []
        main_state = self.memory.state(session_id)
        merge_lock = threading.Lock()

        def run_node(agent_id: str, node_state, node_trace):
            started = time.perf_counter()
            out = self._execute(agent_id, prompt, prompt, history, session_id, request_id, log, node_trace, t0,
                                None, state=node_state)
            return out, started, time.perf_counter()

        for depth, level in enumerate(plan.levels):
            runnable = []
            for agent_id in level:
                blockers = [d for d in plan.hard_deps.get(agent_id, []) if d in failed]
                if blockers:
                    failed.add(agent_id)
                    outcomes.append({"agent_id": agent_id, "status": "skipped", "blocked_by": blockers, "answer": ""})
                    log("dag_node", agent_id=agent_id, status="skipped", blocked_by=blockers, level=depth)
                else:
                    runnable.append(agent_id)
            if not runnable:
                continue
            lt0 = time.perf_counter()
            finished: List[tuple] = []
            if len(runnable) == 1 or dv.dag_max_parallel <= 1:
                for agent_id in runnable:   # one node (or parallelism disabled): run on the live state
                    out, st, en = run_node(agent_id, None, trace)
                    finished.append((agent_id, out, st, en, None))
            else:
                base = _cerx.fork_state(main_state)        # one frozen view of Journe for the whole level
                branches = {a: _cerx.fork_state(base) for a in runnable}
                node_traces: Dict[str, List[Dict[str, Any]]] = {a: [] for a in runnable}
                workers = min(len(runnable), dv.dag_max_parallel)
                # P1 Phase 3: the ONE shared, bounded pool (no executor per request); <= `workers` nodes at once
                calls = [(a, contextvars.copy_context().run, (run_node, a, branches[a], node_traces[a]))
                         for a in runnable]
                for a, (out, st, en) in dv.dag_pool.run_bounded(calls, workers, label=f"dag-l{depth}"):
                    with merge_lock:        # merge in completion order; one writer at a time
                        merged_keys = _cerx.merge_state(main_state, base, branches[a])
                    finished.append((a, out, st, en, merged_keys))
                for a in runnable:          # keep the per-agent trace blocks in plan order
                    trace.extend(node_traces[a])
            timings = []
            for agent_id, (r, ans, gv, nh, waited), st, en, merged_keys in sorted(
                    finished, key=lambda f: runnable.index(f[0])):
                wait_total += waited
                ok = r is not None and not dv.fallback.is_agent_failure(r) and not r.data.get("needs") and \
                    (gv is None or gv.get("verdict") == "PASS")
                if not ok:
                    failed.add(agent_id)
                needs_human = needs_human or nh
                if nh and r is not None:
                    escalated.append((agent_id, r, gv))
                if r is not None:
                    results.append(r)
                if gv is not None:
                    verdicts.append(gv)
                outcomes.append({"agent_id": agent_id, "status": "done" if ok else "failed", "answer": ans,
                                 "data": r.data if r else {}})
                timing = {"agent_id": agent_id, "start_ms": round((st - t0) * 1000, 2),
                          "end_ms": round((en - t0) * 1000, 2), "ms": round((en - st) * 1000, 2)}
                timings.append(timing)
                log("dag_node", agent_id=agent_id, status="done" if ok else "failed", level=depth,
                    parallel=len(runnable) > 1, **({"merged_keys": merged_keys} if merged_keys is not None else {}),
                    **{k: v for k, v in timing.items() if k != "agent_id"})
            info = {"level": depth, "agents": runnable, "parallel": len(runnable) > 1 and dv.dag_max_parallel > 1,
                    "wall_ms": round((time.perf_counter() - lt0) * 1000, 2),
                    "sum_ms": round(sum(t["ms"] for t in timings), 2), "nodes": timings}
            level_info.append(info)
            if info["parallel"]:
                log("dag_parallel_level", **info)
        answer = dv.synthesizer.merge(prompt, outcomes, request_id, session_id)
        dv.prioritizer.record(plan, outcomes, request_id, session_id, execution=level_info)
        decision = OrganizerDecision("task_prioritizer", prompt, f"multi-agent DAG: {' -> '.join(plan.order)}",
                                     1.0, [f"run {a}" for a in plan.order], False, "dag")
        last = results[-1] if results else None
        merged = None
        if last is not None:
            merged = AgentResult(agent_id="task_prioritizer", output=answer, provider=last.provider, model=last.model,
                                 prompt_tokens=sum(x.prompt_tokens for x in results),
                                 completion_tokens=sum(x.completion_tokens for x in results),
                                 data={"dag": {"order": plan.order, "levels": plan.levels, "edges": plan.edges,
                                               "execution": level_info,
                                               "nodes": [{k: v for k, v in o.items() if k != "data"} for o in outcomes]},
                                       **{k: v for o in outcomes for k, v in (o.get("data") or {}).items()
                                          if k in ("hamper", "shipping", "tax", "esg", "inventory", "vendors",
                                                   "cards", "compliance")},
                                       "crag_passed": not failed},
                                 trace=[t for x in results for t in x.trace])
        gsum = None
        if verdicts:
            gsum = {"step": "global_crag", "verdict": "PASS" if all(v.get("verdict") == "PASS" for v in verdicts)
                    else "FAIL", "per_agent": [{"agent_id": o["agent_id"], "verdict": v.get("verdict")}
                                               for o, v in zip([o for o in outcomes if o["status"] != "skipped"], verdicts)]}
        ticket_info = None
        if needs_human and self.human_si is not None and last is not None:
            try:
                aid, bad, bad_gv = escalated[0] if escalated else (last.agent_id, last, None)
                esc = apex_escalation.from_pipeline(
                    aid, [x for x in trace if x.get("agent_id") in (None, aid)], bad.data, bad_gv,
                    self._crag_summary(bad))
                esc["dag_nodes_escalated"] = [a for a, _, _ in escalated]
                t = self.human_si.enqueue(request_id=request_id, session_id=session_id, user_id=user_id,
                                          agent_id=aid, prompt=prompt, ai_answer=answer,
                                          agent_data=bad.data, global_crag=bad_gv or gsum,
                                          crag=self._crag_summary(bad), escalation=esc)
                ticket_info = {"ticket_id": t.id, "status": t.status, "reason": t.reason, "priority": t.priority,
                               "verse": t.verse, "trigger": t.trigger, "detected_by": t.detected_by,
                               "failed_agent": t.failed_agent}
                answer += f"\n\nPart of this request is with our team (Human SI ticket {t.id})."
                log("human_si", **ticket_info)
            except Exception as exc:
                log("human_si", error=str(exc))
        return self._finish(request_id, session_id, user_id, prompt, None, decision, merged, answer, trace, gsum,
                            needs_human, security, history, t0, wait_total, ticket_info)

    # ------------------------------------------------------------- finish
    def _finish(self, request_id: str, session_id: str, user_id: str, prompt: str, route: Optional[RouteDecision],
                decision: OrganizerDecision, result: Optional[AgentResult], answer: str, trace, global_verdict,
                needs_human: bool, security: Dict[str, Any], history, t0: float, lock_wait_ms: float,
                ticket_info: Optional[Dict[str, Any]]) -> OrganizerResult:
        self.memory.append(session_id, "user", prompt)
        self.memory.append(session_id, "assistant", answer)

        org_tok = decision.tokens
        tokens = {
            "organizer_prompt": int(org_tok.get("prompt_tokens", 0)),
            "organizer_completion": int(org_tok.get("completion_tokens", 0)),
            "agent_prompt": result.prompt_tokens if result else 0,
            "agent_completion": result.completion_tokens if result else 0,
        }
        tokens["total"] = sum(tokens.values())
        route_d = asdict(route) if route is not None else {"agent_id": decision.agent_id, "source": decision.path}

        # ---- Part 4: Treewinder writes everything into the tamper-evident ledger
        receipt = None
        if self.treewinder is not None:
            receipt = self.treewinder.record_request(
                request_id=request_id, session_id=session_id, route=route_d, decision=asdict(decision),
                agent_trace=[t for t in trace if t.get("step") == "crag"], global_crag=global_verdict,
                tokens=tokens,
            )
        return OrganizerResult(
            request_id=request_id,
            session_id=session_id,
            route=route_d,
            decision=asdict(decision),
            result=asdict(result) if result else None,
            answer=answer,
            trace=trace,
            crag=self._crag_summary(result),
            global_crag=global_verdict,
            needs_human=needs_human,
            ledger=receipt,
            security=security,
            cacheable=(decision.path not in ("dag", "time_travel", "clarify_v2")
                       and self._cacheable(result, global_verdict, needs_human, history, security)),
            sub_organizer=self.name,
            agent_lock_wait_ms=lock_wait_ms,
            human_si=ticket_info,
            total_latency_ms=round((time.perf_counter() - t0) * 1000, 2),
            tokens=tokens,
        )
