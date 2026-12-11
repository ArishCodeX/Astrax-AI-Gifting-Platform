"""
Flourish - lifecycle: keep every worker, thread and replica alive or cleanly replaced.

    FlourishAgent    restarts dead background monitors, replaces hung sub-organizers, restarts broken
                     sandbox workers and kills orphaned sandbox processes, without stopping the server
    ReplicaManager   heartbeats for the mock server replicas Zenith provisions; a hung replica is removed
"""
from __future__ import annotations

import time
from typing import Any, Callable, Dict, List, Optional, Set

from .base import ActionLog, ADAgent

try:
    import psutil  # type: ignore
except Exception:  # pragma: no cover
    psutil = None


# ============================================================== 3. FlourishAgent
class FlourishAgent(ADAgent):
    name, group = "flourish", "Flourish"

    def __init__(self, log: ActionLog, pool, sandbox, hung_s: float = 300.0):
        super().__init__(log)
        self.pool, self.sandbox, self.hung_s = pool, sandbox, hung_s
        self.services: Dict[str, Any] = {}        # name -> object with _thread, _stop, start()
        self._known_workers: Set[int] = set()
        self.stats = {"services_restarted": 0, "sub_organizers_replaced": 0, "sandbox_restarts": 0,
                      "orphans_killed": 0}

    def watch(self, name: str, service: Any) -> None:
        self.services[name] = service

    # ------------------------------------------------------------ checks
    def _dead_services(self) -> List[Dict[str, Any]]:
        out = []
        for name, svc in self.services.items():
            th, stop = getattr(svc, "_thread", None), getattr(svc, "_stop", None)
            if th is None or th.is_alive() or (stop is not None and stop.is_set()):
                continue   # never started, alive, or stopped on purpose
            svc.start()
            self.stats["services_restarted"] += 1
            out.append(self.act("service_restarted", f"Restarted the {name} background monitor (its thread had died)",
                                "RESTART", service=name))
        return out

    def _hung_sub_organizers(self) -> List[Dict[str, Any]]:
        out = []
        for name, secs in self.pool.busy_for().items():
            if secs < self.hung_s:
                continue
            fresh = self.pool.replace(name)
            if fresh:
                self.stats["sub_organizers_replaced"] += 1
                out.append(self.act("sub_organizer_replaced", f"{name} hung for {secs:.0f}s; replaced by {fresh} "
                                    "(pool size unchanged)", "RESTART", hung=name, replacement=fresh,
                                    busy_s=round(secs, 1)))
        return out

    def _workers(self) -> Dict[int, Any]:
        pool = getattr(self.sandbox, "_pool", None)
        return dict(getattr(pool, "_processes", {}) or {}) if pool is not None else {}

    def _sandbox(self) -> List[Dict[str, Any]]:
        out = []
        if getattr(self.sandbox, "mode", "inline") != "process":
            return out
        pool = getattr(self.sandbox, "_pool", None)
        workers = self._workers()
        dead = [pid for pid, p in workers.items() if not p.is_alive()]
        if pool is not None and (dead or getattr(pool, "_broken", False)):
            self.sandbox._kill_pool()   # the next tool call starts a fresh worker
            self.stats["sandbox_restarts"] += 1
            out.append(self.act("sandbox_restarted", f"Sandbox worker died ({len(dead)} dead); worker pool "
                                "restarted gracefully", "RESTART", dead_pids=dead))
            workers = {}
        current = set(workers)
        orphans = []
        if psutil is not None:
            for pid in self._known_workers - current:
                try:
                    proc = psutil.Process(pid)
                    if proc.is_running() and proc.status() != psutil.STATUS_ZOMBIE:
                        proc.kill()
                        orphans.append(pid)
                except Exception:
                    continue
        self._known_workers = current
        if orphans:
            self.stats["orphans_killed"] += len(orphans)
            out.append(self.act("orphans_killed", f"Killed {len(orphans)} orphaned sandbox process(es)", "KILL",
                                pids=orphans))
        return out

    def tick(self) -> List[Dict[str, Any]]:
        return self._dead_services() + self._hung_sub_organizers() + self._sandbox()

    def status(self) -> Dict[str, Any]:
        svcs = {n: ("running" if getattr(s, "_thread", None) is not None and s._thread.is_alive() else "not running")
                for n, s in self.services.items()}
        return {**super().status(), **self.stats, "services": svcs, "hung_after_s": self.hung_s}


# ============================================================= 8. ReplicaManager
class ReplicaManager(ADAgent):
    """Mock replicas send a heartbeat every tick while running; one silent for `timeout_s` is removed."""
    name, group = "replica_manager", "Flourish"

    def __init__(self, log: ActionLog, zenith, timeout_s: float = 15.0,
                 probe: Optional[Callable[[Any], bool]] = None):
        super().__init__(log)
        self.zenith, self.timeout_s = zenith, timeout_s
        self.probe = probe or (lambda r: r.status == "running")
        self.last_beat: Dict[str, float] = {}
        self.removed = 0

    def heartbeat(self, replica_id: str) -> bool:
        if replica_id not in self.zenith.replicas:
            return False
        self.last_beat[replica_id] = time.time()
        return True

    def simulate_hang(self, replica_id: str) -> bool:
        r = self.zenith.replicas.get(replica_id)
        if r is None:
            return False
        r.status = "hung"
        return True

    def tick(self) -> List[Dict[str, Any]]:
        out, now = [], time.time()
        for rid, r in list(self.zenith.replicas.items()):
            if self.probe(r):
                self.last_beat[rid] = now
                continue
            silent = now - self.last_beat.get(rid, r.started_at)
            if silent >= self.timeout_s:
                self.zenith.replicas.pop(rid, None)
                self.last_beat.pop(rid, None)
                self.removed += 1
                out.append(self.act("replica_removed", f"Removed replica {rid} ({r.endpoint}): no heartbeat for "
                                    f"{silent:.0f}s", "REMOVE", replica=rid, endpoint=r.endpoint,
                                    silent_s=round(silent, 1)))
        for rid in list(self.last_beat):
            if rid not in self.zenith.replicas:
                self.last_beat.pop(rid, None)
        return out

    def status(self) -> Dict[str, Any]:
        now = time.time()
        return {**super().status(), "timeout_s": self.timeout_s, "removed_total": self.removed,
                "replicas": {rid: {"status": r.status, "last_heartbeat_s_ago":
                                   round(now - self.last_beat.get(rid, r.started_at), 1)}
                             for rid, r in self.zenith.replicas.items()}}
