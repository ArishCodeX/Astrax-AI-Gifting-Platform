"""
PyramidApex - Pyramid Verse Part 4: one live view of all 30 verse agents with Human SI at the top.

                               ┌──────────────┐
                               │   Human SI   │  apex: the CEO override queue
                               └──────┬───────┘
                ┌─────────────────────┴─────────────────────┐
        ┌───────┴───────┐        30 agents (core)     ┌───────┴───────┐
        │   AD Verse    │  Claritus | Mini Zenith |   │ Dynamic Verse │  AurX | MemX | CerX
        │    (left)     │  Flourish                   │    (right)    │
        └───────┬───────┘                             └───────┬───────┘
                └─────────────────────┬─────────────────────┘
                          ┌───────────┴───────────┐
                          │ Cyber Triangle Verse  │  base: ZTA | SASE | CSMA
                          └───────────────────────┘

`status()` is what GET /v1/apex/status returns (the React frontend draws the pyramid from it):
for every agent its health (healthy / degraded / critical / stopped / disabled, with the reasons),
its metrics, the threads it runs on and the threads that are inside it right now, and the open Human SI
escalations it raised or caused.

"Threads inside it right now" is measured, not guessed: the call samples every live thread's stack
(sys._current_frames) and reports the threads currently executing one of the agent's methods.
"""
from __future__ import annotations

import sys
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from . import escalation
from .registry import AGENTS, BY_ID, GROUPS, VERSES, AgentSpec

HEALTH_ORDER = {"disabled": -1, "healthy": 0, "stopped": 1, "degraded": 2, "critical": 3}
RECENT_S = 300.0


def _worst(values: List[str]) -> str:
    live = [v for v in values if v != "disabled"]
    if not live:
        return "disabled"
    return max(live, key=lambda v: HEALTH_ORDER.get(v, 0))


def threads_inside(objects: Dict[int, str]) -> Dict[str, List[str]]:
    """{agent_id: [thread names]} for every thread whose stack is currently inside one of the objects' methods."""
    names = {t.ident: t.name for t in threading.enumerate()}
    me = threading.get_ident()
    out: Dict[str, List[str]] = {}
    for ident, frame in sys._current_frames().items():
        if ident == me:
            continue
        hit = set()
        f = frame
        while f is not None:
            code = f.f_code
            if code.co_argcount and code.co_varnames and code.co_varnames[0] == "self":
                try:
                    aid = objects.get(id(f.f_locals.get("self")))
                except Exception:   # pragma: no cover - a frame finishing while we look at it
                    aid = None
                if aid and aid not in hit:
                    hit.add(aid)
                    out.setdefault(aid, []).append(names.get(ident, f"thread-{ident}"))
            f = f.f_back
    return out


class PyramidApex:
    def __init__(self, engine):
        self.engine = engine
        self.started_at = time.time()

    # ----------------------------------------------------------------- wiring
    def enabled(self, verse: str) -> bool:
        c = self.engine.cfg
        return {"cyber": c.cyber_enabled, "ad": c.ad_enabled, "dynamic": c.dynamic_enabled}[verse]

    def orchestrator(self, verse: str):
        e = self.engine
        return {"cyber": e.cyber, "ad": e.ad, "dynamic": e.dynamic}[verse]

    def instance(self, spec: AgentSpec):
        return self.orchestrator(spec.verse).agents[spec.id]

    def background_thread(self, spec: AgentSpec) -> Optional[threading.Thread]:
        if spec.mode != "background":
            return None
        if spec.id == "sandbox_guardian":
            return getattr(self.engine.cyber.sandbox_guardian, "_thread", None)
        return getattr(self.engine.ad, "_thread", None)    # every background AD agent runs on the AD loop

    # ----------------------------------------------------------------- health
    def _recent_errors(self, spec: AgentSpec) -> List[Dict[str, Any]]:
        if spec.verse == "cyber":
            return []
        now = time.time()
        log = self.orchestrator(spec.verse).log
        with log._lock:
            recent = list(log.recent)
        return [r for r in recent if r.get("agent") == spec.id and r.get("verdict") == "ERROR"
                and now - r.get("ts", 0) < RECENT_S]

    def health(self, spec: AgentSpec, agent, st: Dict[str, Any]) -> Tuple[str, List[str]]:
        if not self.enabled(spec.verse):
            return "disabled", [f"{VERSES[spec.verse]['name']} is switched off"]
        reasons: List[str] = []
        level = "healthy"

        def raise_to(new: str, why: str):
            nonlocal level
            reasons.append(why)
            if HEALTH_ORDER[new] > HEALTH_ORDER[level]:
                level = new

        errors = self._recent_errors(spec)
        if errors:
            raise_to("critical", f"{len(errors)} error(s) in the last 5 min: {errors[-1].get('summary', '')}"[:200])
        th = self.background_thread(spec)
        if spec.mode == "background" and not (th and th.is_alive()):
            raise_to("stopped", "background loop not running (it starts with the API server)")
        now = time.time()
        a = spec.id
        if a == "sandbox_guardian":
            recent = [i for i in agent.incidents if now - i["ts"] < RECENT_S]
            if recent:
                raise_to("degraded", f"{len(recent)} sandbox incident(s) in the last 5 min")
        elif a == "token_issuer" and st.get("keys_valid", 1) == 0:
            raise_to("critical", "no valid signing key")
        elif a == "cpuv_governor" and st.get("throttled"):
            raise_to("degraded", f"LLM throttled (CPU {st.get('last_cpu_pct')}%)")
        elif a == "rollback_agent" and st.get("pending_hardening"):
            raise_to("degraded", f"agents waiting for prompt hardening: {st['pending_hardening']}")
        elif a == "fallback_router" and st.get("tripped"):
            raise_to("degraded", f"tripped agents: {st['tripped']}")
        elif a == "hallucination_checker":
            if st.get("load_error"):
                raise_to("degraded", f"NLI model unavailable, maths check only ({st['load_error'][:80]})")
            v = st.get("verdicts") or {}
            checked = v.get("SUPPORTED", 0) + v.get("UNSUPPORTED", 0)
            if checked >= 10 and v.get("UNSUPPORTED", 0) / checked > 0.3:
                raise_to("degraded", f"{v['UNSUPPORTED']}/{checked} answers unsupported")
        elif a == "context_compressor" and st.get("llm_failures") and getattr(agent, "last_method", None) == "extractive":
            raise_to("degraded", f"LLM summaries failing ({st['llm_failures']}), using extractive fallback")
        return level, reasons or ["ok"]

    # ----------------------------------------------------------------- status
    def agent_status(self, spec: AgentSpec, inside: Dict[str, List[str]],
                     escalations: Dict[str, int]) -> Dict[str, Any]:
        agent = self.instance(spec)
        try:
            raw = agent.status()
        except Exception as exc:   # one broken status() must not hide the other 29
            raw = {"status_error": f"{type(exc).__name__}: {exc}"}
        metrics = {k: v for k, v in raw.items() if k not in ("group", "triangle", "last_action")}
        level, reasons = self.health(spec, agent, raw)
        if "status_error" in raw:
            level, reasons = "critical", [raw["status_error"]]
        th = self.background_thread(spec)
        active = inside.get(spec.id, [])
        return {
            "id": spec.id, "title": spec.title, "verse": spec.verse, "group": spec.group, "role": spec.role,
            "health": level, "health_reasons": reasons,
            "metrics": metrics,
            "last_action": raw.get("last_action") or getattr(agent, "last_action", None),
            "threads": {"mode": spec.mode,
                        "background": {"name": th.name, "alive": th.is_alive()} if th is not None else None,
                        "active": active, "active_count": len(active)},
            "escalations_open": escalations.get(spec.id, 0),
        }

    def _escalation_counts(self) -> Dict[str, int]:
        counts: Dict[str, int] = {}
        for t in self.engine.human_si.queue("OPEN", 10_000):
            for who in {t.get("detected_by"), t.get("failed_agent")}:
                if who:
                    counts[who] = counts.get(who, 0) + 1
        return counts

    def verse_status(self, verse: str, agents: List[Dict[str, Any]]) -> Dict[str, Any]:
        mine = [a for a in agents if a["verse"] == verse]
        orch = self.orchestrator(verse)
        extra: Dict[str, Any] = {}
        if verse == "cyber":
            from ..cyber_verse.orchestrator import INGRESS_ORDER
            extra = {"stats": dict(orch.stats), "ingress_order": INGRESS_ORDER, "mesh": orch.mesh.status()}
        elif verse == "ad":
            extra = {"loop_running": orch.running, "interval_s": orch.interval_s, "ticks": orch.ticks,
                     "last_tick": orch.last_tick, "actions_logged": orch.log.count}
        else:
            extra = {"actions_logged": orch.log.count, "dag_max_parallel": orch.dag_max_parallel}
        return {
            **VERSES[verse], "id": verse, "enabled": self.enabled(verse),
            "health": _worst([a["health"] for a in mine]),
            "agents": len(mine),
            "by_health": {h: sum(a["health"] == h for a in mine) for h in HEALTH_ORDER if any(a["health"] == h for a in mine)},
            "groups": {g: [a["id"] for a in mine if a["group"] == g] for g in GROUPS[verse]},
            "active_threads": sum(a["threads"]["active_count"] for a in mine),
            "escalations_open": self.engine.human_si.stats()["open_by_verse"].get(verse, 0),
            **extra,
        }

    def apex_status(self) -> Dict[str, Any]:
        hs = self.engine.human_si
        open_tickets = hs.queue("OPEN", 50)
        keep = ("id", "kind", "priority", "reason", "verse", "trigger", "detected_by", "failed_agent", "agent_id",
                "waiting_s", "created_at", "escalation")
        return {"name": "Human SI", "position": "apex", "role": "CEO override queue: every verse escalates here",
                "stats": hs.stats(), "open_tickets": [{k: t.get(k) for k in keep} for t in open_tickets],
                "triggers": {k: {**v, "verse_name": VERSES[v["verse"]]["name"]} for k, v in escalation.TRIGGERS.items()}}

    def core_status(self) -> Dict[str, Any]:
        e = self.engine
        ledger = (e.ad.claritus._ledger_health() if getattr(e, "ad", None) is not None
                  else {"blocks": len(e.ledger), "chain_valid": e.ledger.verify().valid})
        locked = {a: st.status for a, st in e.devops.state.items() if st.status != "healthy"}
        return {"organizer_pool": {"size": e.pool.size, "active": e.pool.active, "slow_lane_queued": e.gate.queued},
                "swarm": [{"id": p.id, "name": p.name, "devops": locked.get(p.id, "healthy")} for p in e.catalog.all()],
                "ledger": {"blocks": ledger.get("blocks"), "chain_valid": ledger.get("chain_valid")},
                "llm": f"{e.llm.provider}:{e.llm.model}"}

    def threads_summary(self) -> Dict[str, Any]:
        groups: Dict[str, int] = {}
        bg = []
        for t in threading.enumerate():
            key = t.name.split("_")[0].rstrip("0123456789-") if t.name.startswith(("dag-l", "AnyIO", "ThreadPool")) \
                else t.name
            groups[key] = groups.get(key, 0) + 1
            if t.name in ("ad-verse", "sandbox-guardian", "devops-agent", "zenith"):
                bg.append({"name": t.name, "alive": t.is_alive(), "daemon": t.daemon})
        return {"total": threading.active_count(), "background_loops": bg, "by_name": groups}

    def status(self) -> Dict[str, Any]:
        t0 = time.perf_counter()
        objects = {}
        for spec in AGENTS:
            try:
                objects[id(self.instance(spec))] = spec.id
            except Exception:
                pass
        inside = threads_inside(objects)
        esc = self._escalation_counts()
        agents = [self.agent_status(s, inside, esc) for s in AGENTS]
        verses = {v: self.verse_status(v, agents) for v in VERSES}
        by_health = {h: sum(a["health"] == h for a in agents) for h in HEALTH_ORDER}
        return {
            "pyramid": {"agents": len(agents), "verses": len(verses), "health": _worst([a["health"] for a in agents]),
                        "by_health": {k: v for k, v in by_health.items() if v},
                        "active_threads": sum(a["threads"]["active_count"] for a in agents),
                        "escalations_open": self.engine.human_si.stats()["open"],
                        "uptime_s": round(time.time() - self.started_at, 1)},
            "apex": self.apex_status(),
            "verses": verses,
            "agents": agents,
            "core": self.core_status(),
            "threads": self.threads_summary(),
            "generated_at": time.time(),
            "took_ms": round((time.perf_counter() - t0) * 1000, 2),
        }

    def agent(self, agent_id: str) -> Optional[Dict[str, Any]]:
        spec = BY_ID.get(agent_id)
        if spec is None:
            return None
        objects = {id(self.instance(spec)): spec.id}
        return self.agent_status(spec, threads_inside(objects), self._escalation_counts())

    def diagram(self) -> str:
        from .mermaid import pyramid_mermaid
        return pyramid_mermaid()

    def boot_line(self) -> str:
        on = [v for v in VERSES if self.enabled(v)]
        names = ", ".join("%s %d" % (VERSES[v]["name"], sum(1 for a in AGENTS if a.verse == v)) for v in on)
        return (f"Pyramid Apex: {sum(1 for a in AGENTS if a.verse in on)}/{len(AGENTS)} verse agents online "
                f"({names or 'all verses off'}), Human SI on top "
                f"({self.engine.human_si.stats()['open']} open tickets)")
