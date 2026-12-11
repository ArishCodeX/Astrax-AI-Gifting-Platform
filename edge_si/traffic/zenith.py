"""
Zenith - the auto-scaler of the Pyramid Verse ("when traffic gets heated, Zenith
dynamically creates a copy of the server and kills traffic latency").

Every `interval_s` Zenith reads the Traffic Gate:

  HEAT   the slow queue is >= `heat_ratio` full, or requests were shed since the
         last check. Traffic is "heated".
  CALM   nothing queued and the gate is under `calm_ratio` busy, continuously for
         `cooldown_s`.

Heated:
  1. log a "zenith" SCALE_REQUEST block to the Treewinder ledger (always, before acting)
  2. pool <  auto_max  -> add sub-organizers right away (5 -> 6 -> 7 -> 8), log SCALED_UP
  3. pool >= auto_max  -> the Apex: needs_human=true. A ticket goes to the CEO's Human SI
     queue; nothing is provisioned until the CEO approves (pool up to max_pool = 10)
  4. pool == max_pool and still heated -> request a new server replica (a mock
     microservice instance), which ALWAYS needs CEO approval
Calm:
  kill replicas first, then remove the extra sub-organizers one step at a time back to
  the base size. Every action is a ledger block, so the scaling history is auditable.

A CEO approval that arrives after `approval_ttl_s` is logged as expired and not applied:
traffic has changed since it was asked for.
"""
from __future__ import annotations

import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional

from ..apex import escalation as apex_escalation


@dataclass
class Replica:
    """A mock microservice instance: what a real deployment would get from a container orchestrator."""
    id: str
    endpoint: str
    started_at: float
    approved_by: str
    status: str = "running"


class Zenith:
    ACTION = "zenith_scale"

    def __init__(self, pool, gate, treewinder, human_si=None, *, base_size: int = 5, max_pool: int = 10,
                 auto_max: int = 8, step: int = 1, heat_ratio: float = 0.75, calm_ratio: float = 0.5,
                 cooldown_s: float = 60.0, interval_s: float = 5.0, max_replicas: int = 2,
                 approval_ttl_s: float = 900.0):
        self.pool, self.gate, self.treewinder, self.human_si = pool, gate, treewinder, human_si
        self.base_size, self.max_pool, self.auto_max = base_size, max(max_pool, base_size), min(auto_max, max_pool)
        self.step, self.heat_ratio, self.calm_ratio = max(1, step), heat_ratio, calm_ratio
        self.cooldown_s, self.interval_s, self.max_replicas = cooldown_s, interval_s, max_replicas
        self.approval_ttl_s = approval_ttl_s
        self.replicas: Dict[str, Replica] = {}
        self.events: List[Dict[str, Any]] = []
        self._last_shed = gate.stats.get("shed", 0)
        self._calm_since: Optional[float] = None
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.ticks = 0
        if human_si is not None:
            human_si.register_handler(self.ACTION, self._on_decision)

    # ------------------------------------------------------------------ sensing
    def heat(self) -> Dict[str, Any]:
        g = self.gate
        shed_now = g.stats.get("shed", 0)
        new_shed = shed_now - self._last_shed
        queue_ratio = g.queued / max(g.slow_queue_max, 1)
        return {"active": g.active, "queued": g.queued, "slow_queue_max": g.slow_queue_max,
                "queue_ratio": round(queue_ratio, 2), "shed_since_last_check": int(new_shed),
                "utilisation": g.utilisation(), "standard_slots": g.standard_slots,
                "heated": queue_ratio >= self.heat_ratio or new_shed > 0,
                "calm": g.queued == 0 and g.utilisation() < self.calm_ratio}

    # ------------------------------------------------------------------- acting
    def _log(self, verdict: str, **payload: Any) -> Dict[str, Any]:
        entry = {"ts": time.time(), "verdict": verdict, "pool_size": self.pool.size,
                 "replicas": len(self.replicas), **payload}
        blk = self.treewinder.record_event("zenith", entry, request_id=payload.get("scale_id", "-"),
                                           agent_id="zenith", verdict=verdict)
        entry["ledger_block"] = {"index": blk.index, "hash": blk.hash}
        self.events.append(entry)
        del self.events[:-100]
        return entry

    def _resize(self, target: int) -> List[str]:
        cur = self.pool.size
        changed = self.pool.grow(target - cur) if target > cur else self.pool.shrink(cur - target, floor=self.base_size)
        self.gate.resize(self.pool.size)
        return changed

    def _pending(self) -> List[Any]:
        return self.human_si.pending_approvals(self.ACTION) if self.human_si else []

    def check(self) -> List[Dict[str, Any]]:
        """One Zenith pass. Returns the ledger entries it wrote."""
        out: List[Dict[str, Any]] = []
        with self._lock:
            self.ticks += 1
            h = self.heat()
            self._last_shed = self.gate.stats.get("shed", 0)
            if h["heated"]:
                self._calm_since = None
                out += self._scale_up(h)
            elif h["calm"]:
                now = time.time()
                self._calm_since = self._calm_since or now
                if now - self._calm_since >= self.cooldown_s:
                    out += self._scale_down(h)
                    self._calm_since = now  # one step per cooldown period
            else:
                self._calm_since = None
        return out

    def _scale_up(self, h: Dict[str, Any]) -> List[Dict[str, Any]]:
        out = []
        size = self.pool.size
        if size < self.max_pool:
            target = min(size + self.step, self.max_pool)
            sid = f"scale-{uuid.uuid4().hex[:8]}"
            needs_human = target > self.auto_max
            out.append(self._log("SCALE_REQUEST", scale_id=sid, kind="sub_organizers", from_size=size,
                                 to_size=target, heat=h, needs_human=needs_human))
            if not needs_human:
                added = self._resize(target)
                out.append(self._log("SCALED_UP", scale_id=sid, added=added, heat=h))
            else:
                out += self._ask_ceo(sid, "sub_organizers", max(target, self.max_pool), h)
        elif len(self.replicas) < self.max_replicas:
            sid = f"scale-{uuid.uuid4().hex[:8]}"
            out.append(self._log("SCALE_REQUEST", scale_id=sid, kind="server_replica",
                                 to_replicas=len(self.replicas) + 1, heat=h, needs_human=True))
            out += self._ask_ceo(sid, "server_replica", len(self.replicas) + 1, h)
        return out

    def _ask_ceo(self, sid: str, kind: str, target: int, h: Dict[str, Any]) -> List[Dict[str, Any]]:
        if self.human_si is None:
            return [self._log("DENIED", scale_id=sid, kind=kind, reason="no Human SI layer to approve it")]
        if any(t.details.get("kind") == kind for t in self._pending()):
            return []   # already waiting for the CEO on this; don't flood the queue
        what = (f"grow the sub-organizer pool from {self.pool.size} to {target}" if kind == "sub_organizers"
                else f"provision server replica #{target}")
        t = self.human_si.request_approval(
            action=self.ACTION, requested_by="zenith",
            title=f"Zenith asks to {what}: slow queue {h['queued']}/{h['slow_queue_max']}, "
                  f"{h['shed_since_last_check']} requests shed since the last check.",
            details={"scale_id": sid, "kind": kind, "target": target, "heat": h, "requested_at": time.time()},
            escalation=apex_escalation.make(
                "zenith_scaling", "organizer_pool",
                [f"slow queue {h['queued']}/{h['slow_queue_max']}", f"{h['shed_since_last_check']} requests shed",
                 f"asks to {what}"]))
        return [self._log("AWAITING_CEO", scale_id=sid, kind=kind, target=target, ticket_id=t.id, needs_human=True)]

    def _on_decision(self, ticket, approved: bool, by: str) -> Dict[str, Any]:
        """Called by Human SI when the CEO approves or denies a scale request."""
        d = ticket.details
        with self._lock:
            if not approved:
                self._log("DENIED", scale_id=d["scale_id"], kind=d["kind"], by=by, ticket_id=ticket.id)
                return {"applied": False, "detail": "denied by the CEO"}
            if time.time() - d.get("requested_at", 0) > self.approval_ttl_s:
                self._log("EXPIRED", scale_id=d["scale_id"], kind=d["kind"], by=by, ticket_id=ticket.id)
                return {"applied": False, "detail": "approved too late; traffic has changed, nothing provisioned"}
            if d["kind"] == "sub_organizers":
                added = self._resize(min(int(d["target"]), self.max_pool))
                e = self._log("SCALED_UP", scale_id=d["scale_id"], kind="sub_organizers", added=added, by=by,
                              ticket_id=ticket.id)
                return {"applied": True, "pool_size": self.pool.size, "added": added, "ledger_block": e["ledger_block"]}
            if len(self.replicas) >= self.max_replicas:
                return {"applied": False, "detail": f"already at the {self.max_replicas}-replica limit"}
            r = Replica(id=f"replica-{uuid.uuid4().hex[:6]}", endpoint=f"http://edge-si-replica-{len(self.replicas) + 1}:8000",
                        started_at=time.time(), approved_by=by)
            self.replicas[r.id] = r
            e = self._log("REPLICA_UP", scale_id=d["scale_id"], kind="server_replica", replica=asdict(r), by=by,
                          ticket_id=ticket.id)
            return {"applied": True, "replica": asdict(r), "ledger_block": e["ledger_block"]}

    def _scale_down(self, h: Dict[str, Any]) -> List[Dict[str, Any]]:
        if self.replicas:
            rid = sorted(self.replicas, key=lambda k: self.replicas[k].started_at)[-1]
            r = self.replicas.pop(rid)
            r.status = "stopped"
            return [self._log("REPLICA_DOWN", kind="server_replica", replica=asdict(r), heat=h)]
        if self.pool.size > self.base_size:
            removed = self._resize(max(self.pool.size - self.step, self.base_size))
            return [self._log("SCALED_DOWN", kind="sub_organizers", removed=removed, heat=h)]
        return []

    # --------------------------------------------------------------- background
    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()

        def loop():
            while not self._stop.wait(self.interval_s):
                try:
                    self.check()
                except Exception as exc:  # the scaler must never die
                    print(f"[edge_si] zenith check failed: {exc}")

        self._thread = threading.Thread(target=loop, name="zenith", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def status(self) -> Dict[str, Any]:
        return {
            "running": bool(self._thread and self._thread.is_alive()), "interval_s": self.interval_s,
            "ticks": self.ticks, "pool_size": self.pool.size, "base_size": self.base_size,
            "auto_max": self.auto_max, "max_pool": self.max_pool, "gate_slots": self.gate.standard_slots,
            "heat": self.heat(), "replicas": [asdict(r) for r in self.replicas.values()],
            "pending_approvals": [t.id for t in self._pending()], "recent_events": self.events[-20:],
        }
