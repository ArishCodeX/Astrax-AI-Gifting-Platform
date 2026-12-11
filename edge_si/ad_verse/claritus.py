"""
Claritus 2.0 - state, memory and consistency.

    ClaritusCore      the central state manager: active requests, pool size, health of every verse
    MemoryAllocator   caps Journe 2.0 per conversation (default 50 facts), evicting the oldest
    StateReconciler   checkpoints Journe 2.0 before every agent run; a tool crash half-way rolls it back
    RollbackAgent     a failed prompt hardening or deployment -> previous system prompt + bad cache cleared
"""
from __future__ import annotations

import copy
import threading
import time
from collections import OrderedDict
from typing import Any, Callable, Dict, List, Optional

from ..fusion import journe
from ..fusion.journe import LEGACY_KEYS
from ..tools.base import TOOL_FAILURES
from .base import ActionLog, ADAgent


# =============================================================== 1. ClaritusCore
class ClaritusCore(ADAgent):
    """One place that knows the live state of the whole system. Logs only when a verse's health changes."""
    name, group = "claritus_core", "Claritus 2.0"

    def __init__(self, log: ActionLog, engine, verify_every_s: float = 60.0):
        super().__init__(log)
        self.engine = engine
        self.verify_every_s = verify_every_s
        self._ledger_ok = (True, 0.0)
        self._last_health: Dict[str, str] = {}
        self.extra_verses: Dict[str, Callable[[], Dict[str, Any]]] = {}

    def _ledger_health(self) -> Dict[str, Any]:
        ok, at = self._ledger_ok
        if time.time() - at > self.verify_every_s:
            ok = self.engine.ledger.verify().valid
            self._ledger_ok = (ok, time.time())
        return {"health": "healthy" if ok else "down", "blocks": len(self.engine.ledger), "chain_valid": ok}

    def verses(self) -> Dict[str, Dict[str, Any]]:
        e = self.engine
        out: Dict[str, Dict[str, Any]] = {"treewinder": self._ledger_health()}
        if e.cfg.cyber_enabled:
            cs = e.cyber.stats
            recent = [i for i in e.cyber.sandbox_guardian.incidents if time.time() - i["ts"] < 300]
            out["cyber_verse"] = {"health": "degraded" if recent else "healthy", **cs,
                                  "blocked_users": len(e.cyber.firewall.status().get("blocked", []))}
        else:
            out["cyber_verse"] = {"health": "off"}
        locked = [a for a, st in e.devops.state.items() if st.status == "locked_out"]
        out["devops"] = {"health": "degraded" if locked else "healthy", "locked_out_agents": locked}
        hs = e.human_si.stats()
        out["human_si"] = {"health": "degraded" if hs["high_priority_open"] else "healthy",
                           "open": hs["open"], "high_priority_open": hs["high_priority_open"]}
        out["zenith"] = {"health": "healthy", "pool_size": e.pool.size, "replicas": len(e.zenith.replicas)}
        out["sandbox"] = {"health": "healthy", "mode": e.sandbox.mode,
                          "worker_restarts": e.sandbox.stats.get("worker_restarts", 0)}
        for name, fn in self.extra_verses.items():
            out[name] = fn()
        return out

    def snapshot(self) -> Dict[str, Any]:
        e = self.engine
        return {
            "active_requests": e.pool.active + e.gate.queued,
            "in_sub_organizers": e.pool.active, "in_slow_lane": e.gate.queued,
            "pool_size": e.pool.size, "gate_slots": e.gate.standard_slots,
            "sessions": len(e.memory.sessions()),
            "verses": self.verses(),
        }

    def tick(self) -> List[Dict[str, Any]]:
        health = {k: v.get("health", "?") for k, v in self.verses().items()}
        changed = {k: (self._last_health.get(k), h) for k, h in health.items() if self._last_health.get(k) != h}
        first = not self._last_health
        self._last_health = health
        if not changed or first:
            return []
        worst = "DOWN" if "down" in health.values() else ("DEGRADED" if "degraded" in health.values() else "HEALTHY")
        text = ", ".join(f"{k} {a or 'new'} -> {b}" for k, (a, b) in changed.items())
        return [self.act("health_changed", f"Verse health changed: {text}", worst, health=health)]

    def status(self) -> Dict[str, Any]:
        return {**super().status(), "last_health": self._last_health}


# ============================================================ 4. MemoryAllocator
class MemoryAllocator(ADAgent):
    """Journe 2.0 gets at most `max_keys` facts per conversation; the oldest facts go first.

    P0 fix (data race): the periodic pass runs on the AD Verse thread, so it may only touch a conversation's
    Journe while holding THAT conversation's session lock - the same lock every request holds for its whole
    run. It never waits for the lock: a busy conversation is skipped and trimmed on the next pass (and
    StateReconciler already trims synchronously, inside the request, after every successful agent run).
    It also runs the SessionMemory TTL sweep, which frees everything an idle conversation held."""
    name, group = "memory_allocator", "Claritus 2.0"

    def __init__(self, log: ActionLog, memory, max_keys: int = 50, session_locks=None):
        super().__init__(log)
        self.memory, self.max_keys = memory, max_keys
        self.session_locks = session_locks
        self.evicted = 0
        self.skipped_busy = 0
        self.sessions_expired = 0
        self.sweep_every_s = 1.0      # the TTL sweep is a database query: at most once a second
        self._last_sweep = float("-inf")

    def enforce(self, session_id: str, state: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        board = state.get("journe")
        if not board or len(board.get("facts", {})) <= self.max_keys:
            return None
        facts = board["facts"]
        oldest = sorted(facts, key=lambda k: facts[k].get("ts") or 0)[: len(facts) - self.max_keys]
        for k in oldest:
            facts.pop(k, None)
            if k in LEGACY_KEYS:
                state.pop(LEGACY_KEYS[k], None)
        board["stack"] = [s for s in board.get("stack", []) if s.get("key") not in oldest][-journe.MAX_STACK:]
        self.evicted += len(oldest)
        return self.act("journe_trimmed", f"Trimmed {len(oldest)} oldest Journe keys in session {session_id} "
                        f"(limit {self.max_keys})", session_id=session_id, evicted=oldest, kept=len(facts))

    def tick(self) -> List[Dict[str, Any]]:
        out = []
        sweep = getattr(self.memory, "sweep", None)
        if sweep is not None and time.monotonic() - self._last_sweep >= self.sweep_every_s:
            self._last_sweep = time.monotonic()
            expired = sweep()
            if expired:
                self.sessions_expired += len(expired)
                out.append(self.act("sessions_expired", f"Freed {len(expired)} idle conversation(s) past the "
                                    f"session TTL (history, Journe, owner, locks, versions)", count=len(expired)))
        ids = self.memory.cached_ids() if hasattr(self.memory, "cached_ids") else list(self.memory._state)
        for sid in ids:     # only working copies can grow; saved versions were trimmed before they were saved
            if not self._over_limit(sid):
                continue        # cheap unlocked peek (len() of a dict never iterates it); re-checked under the lock
            if self.session_locks is None:
                e = self._enforce_by_id(sid)
            else:
                with self.session_locks.try_hold(sid, holder="memory_allocator") as got:
                    if not got:
                        self.skipped_busy += 1   # a request is using it right now; next pass
                        continue
                    e = self._enforce_by_id(sid)
            if e:
                out.append(e)
        return out

    def _over_limit(self, sid: str) -> bool:
        st = self.memory.peek_state(sid) if hasattr(self.memory, "peek_state") else self.memory._state.get(sid)
        board = (st or {}).get("journe") or {}
        return len(board.get("facts") or ()) > self.max_keys

    def _enforce_by_id(self, sid: str) -> Optional[Dict[str, Any]]:
        st = self.memory.peek_state(sid) if hasattr(self.memory, "peek_state") else self.memory._state.get(sid)
        e = self.enforce(sid, st) if st is not None else None
        if e and hasattr(self.memory, "commit"):
            self.memory.commit(sid, "memory_allocator")   # we hold the session lock: save the trimmed version
        return e

    def status(self) -> Dict[str, Any]:
        return {**super().status(), "max_keys": self.max_keys, "evicted_total": self.evicted,
                "skipped_busy_sessions": self.skipped_busy, "sessions_expired": self.sessions_expired}


# ============================================================ 9. StateReconciler
def _run_failed(result) -> bool:
    data = getattr(result, "data", None) or {}
    if "crag_passed" in data:
        return not data["crag_passed"]
    outs = [t for t in getattr(result, "trace", []) if t.get("stage") == "tool_output"]
    return bool(outs) and outs[-1].get("verdict") == "FAIL"


class Transaction:
    """One agent run on one conversation. Watches tool failures through a context variable."""

    def __init__(self, rec: "StateReconciler", session_id: str, state: Dict[str, Any], agent_id: str, request_id: str):
        self.rec, self.session_id, self.state, self.agent_id, self.request_id = rec, session_id, state, agent_id, request_id
        self.checkpoint = copy.deepcopy(state)
        self.failures: List[Dict[str, Any]] = []
        self._token = TOOL_FAILURES.set(self.failures)
        self.closed = False

    def _close(self) -> None:
        if not self.closed:
            self.closed = True
            try:
                TOOL_FAILURES.reset(self._token)
            except ValueError:  # pragma: no cover - reset from another context
                TOOL_FAILURES.set(None)

    def rollback(self, reason: str) -> Optional[Dict[str, Any]]:
        self._close()
        return self.rec._rollback(self, reason)

    def finish(self, result) -> Optional[Dict[str, Any]]:
        """Commit, or roll back if a tool crashed and the run did not recover."""
        self._close()
        if self.failures and _run_failed(result):
            errs = "; ".join(f"{f['tool']}: {f['error']}" for f in self.failures[:3])
            return self.rec._rollback(self, f"tool crashed half-way ({errs})")
        self.rec._commit(self)
        return None


class StateReconciler(ADAgent):
    """Last known good checkpoint per conversation. A crashed run never leaves half-written Journe facts."""
    name, group = "state_reconciler", "Claritus 2.0"

    def __init__(self, log: ActionLog, allocator: Optional[MemoryAllocator] = None, max_sessions: int = 1000):
        super().__init__(log)
        self.allocator = allocator
        self.max_sessions = max_sessions
        self._good: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
        self._lock = threading.Lock()
        self.stats = {"commits": 0, "rollbacks": 0, "clean_failures": 0}

    def begin(self, session_id: str, state: Dict[str, Any], agent_id: str, request_id: str = "-") -> Transaction:
        return Transaction(self, session_id, state, agent_id, request_id)

    def _commit(self, t: Transaction) -> None:
        if self.allocator is not None:
            self.allocator.enforce(t.session_id, t.state)
        with self._lock:
            self._good[t.session_id] = {"ts": time.time(), "request_id": t.request_id, "agent_id": t.agent_id,
                                        "state": copy.deepcopy(t.state)}
            self._good.move_to_end(t.session_id)
            while len(self._good) > self.max_sessions:
                self._good.popitem(last=False)
            self.stats["commits"] += 1

    def _rollback(self, t: Transaction, reason: str) -> Optional[Dict[str, Any]]:
        if t.state == t.checkpoint:
            self.stats["clean_failures"] += 1   # it failed before writing anything: nothing to undo
            return None
        before = set(journe.snapshot(t.state)["facts"])
        t.state.clear()
        t.state.update(copy.deepcopy(t.checkpoint))
        after = set(journe.snapshot(t.state)["facts"])
        self.stats["rollbacks"] += 1
        e = self.act("journe_rolled_back", f"Rolled back Journe for session {t.session_id} after {t.agent_id} "
                     f"failed: {reason}", "ROLLBACK", request_id=t.request_id, session_id=t.session_id,
                     agent_id=t.agent_id, reason=reason, discarded_keys=sorted(before - after),
                     restored_keys=sorted(after))
        return {"action": "rollback", "reason": reason, "discarded_keys": sorted(before - after),
                "ledger_block": e["ledger_block"]}

    def last_good(self, session_id: str) -> Optional[Dict[str, Any]]:
        g = self._good.get(session_id)
        return None if g is None else {k: v for k, v in g.items() if k != "state"} | {
            "journe_keys": sorted(journe.snapshot(copy.deepcopy(g["state"]))["facts"])}

    def restore(self, session_id: str, state: Dict[str, Any], reason: str = "manual restore") -> Optional[Dict[str, Any]]:
        g = self._good.get(session_id)
        if g is None:
            return None
        state.clear()
        state.update(copy.deepcopy(g["state"]))
        self.stats["rollbacks"] += 1
        return self.act("journe_restored", f"Restored session {session_id} to its last good checkpoint "
                        f"({g['request_id']})", "ROLLBACK", session_id=session_id, reason=reason)

    def forget(self, session_id: str) -> None:
        """SessionMemory eviction hook: drop the conversation's last-good checkpoint (a deep copy)."""
        with self._lock:
            self._good.pop(session_id, None)

    def status(self) -> Dict[str, Any]:
        return {**super().status(), **self.stats, "checkpoints": len(self._good)}


# ============================================================== 10. RollbackAgent
class RollbackAgent(ADAgent):
    """
    Keeps every prompt version an agent had. When the DevOpsAgent's prompt hardening does not fix an
    agent (the playbook has to escalate to safe mode / tool lockout), or a deployment fails, the agent
    goes back to its previous system prompt and the cache entries made since the change are cleared.
    """
    name, group = "rollback_agent", "Claritus 2.0"

    def __init__(self, log: ActionLog, controls, cache, secondary=None, ledger=None):
        super().__init__(log)
        self.controls, self.cache, self.secondary, self.ledger = controls, cache, secondary, ledger
        self.versions: Dict[str, List[Dict[str, Any]]] = {}
        self.pending: Dict[str, Dict[str, Any]] = {}       # agent -> hardening not yet proven
        self._lock = threading.Lock()

    def _version(self, agent_id: str, patches: List[str], source: str) -> Dict[str, Any]:
        vs = self.versions.setdefault(agent_id, [{"version": 0, "patches": [], "ts": 0.0, "source": "base"}])
        v = {"version": vs[-1]["version"] + 1, "patches": list(patches), "ts": time.time(), "source": source}
        vs.append(v)
        return v

    # ------------------------------------------------------------- triggers
    def on_devops(self, entry: Dict[str, Any]) -> None:
        agent, action = entry.get("agent_id"), entry.get("action")
        if not agent:
            return
        if action == "prompt_hardening":
            added = (entry.get("detail") or {}).get("prompt_rules_added", [])
            now = self.controls.prompt_patches(agent)
            before = [r for r in now if r not in added]
            with self._lock:
                self._version(agent, now, "devops:prompt_hardening")
                self.pending[agent] = {"before": before, "ts": time.time()}
        elif action in ("safe_mode", "tool_lockout") and agent in self.pending:
            self.rollback(agent, f"prompt hardening did not fix {agent} (DevOps escalated to {action})")
        elif action in ("recovered", "manual_reset"):
            self.pending.pop(agent, None)

    def on_deployment(self, event: Dict[str, Any]) -> List[Dict[str, Any]]:
        if str(event.get("status", "")).upper() not in ("FAILED", "ROLLED_BACK"):
            return []
        dep = event.get("deployment_id", "?")
        since = time.time() - 3600
        if self.ledger is not None:
            started = [b for b in self.ledger.blocks(kind="deployment", request_id=dep, limit=1000)
                       if b.verdict == "STARTED"]
            if started:
                since = min(b.ts for b in started)
        agents = [a for a, vs in self.versions.items() if vs[-1]["ts"] >= since]
        out = [self.rollback(a, f"deployment {dep} failed", since=since) for a in agents]
        if not agents:
            n = self.clear_cache(None, since)
            out.append(self.act("cache_cleared", f"Deployment {dep} failed: cleared {n} cache entries made "
                                f"during it", "ROLLBACK", deployment_id=dep, cleared=n))
        return out

    # ------------------------------------------------------------- actions
    def clear_cache(self, agent_id: Optional[str], since: float) -> int:
        n = 0
        for e in list(self.cache.entries()):
            if e.created_at >= since and (agent_id is None or e.metadata.get("agent_id") == agent_id):
                n += int(self.cache.remove(e.id))
        sec = self.secondary
        if sec is not None:
            with sec._lock:
                keep = [(v, a) for v, a in sec._entries
                        if not (a.created_at >= since and (agent_id is None or
                                ((a.result.get("result") or {}).get("agent_id") == agent_id)))]
                n += len(sec._entries) - len(keep)
                sec._entries = keep
        return n

    def rollback(self, agent_id: str, reason: str, since: Optional[float] = None) -> Dict[str, Any]:
        with self._lock:
            p = self.pending.pop(agent_id, None)
            vs = self.versions.get(agent_id, [])
            if p is not None:
                target, since = p["before"], since or p["ts"]
            elif len(vs) >= 2:
                target, since = vs[-2]["patches"], since or vs[-1]["ts"]
            else:
                target, since = [], since or 0.0
            bad = self.controls.prompt_patches(agent_id)
            self.controls.set_prompt_patches(agent_id, target)
            self._version(agent_id, target, "rollback")
        cleared = self.clear_cache(agent_id, since)
        return self.act("prompt_rolled_back", f"Rolled {agent_id} back to its previous system prompt and cleared "
                        f"{cleared} cache entries: {reason}", "ROLLBACK", target_agent=agent_id, reason=reason,
                        removed_rules=[r for r in bad if r not in target], restored_rules=target,
                        cache_entries_cleared=cleared)

    def status(self) -> Dict[str, Any]:
        return {**super().status(), "pending_hardening": sorted(self.pending),
                "versions": {a: vs[-1]["version"] for a, vs in self.versions.items()}}
