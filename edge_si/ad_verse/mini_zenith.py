"""
Mini Zenith - scaling and compute, below the level of the global Zenith auto-scaler.

    MiniZenith       one agent's lock queue too long (wait > 500 ms) -> an isolated duplicate of THAT agent
    CPUVGovernor     system CPU >= 85% -> TokenMinimizer budget and LLM output window cut until CPU < 70%
    CacheOptimizer   prunes semantic-cache entries older than 1 h, or never hit after a grace period
    DBSharder        (mock) shards the product catalog by category so a search scans one shard
"""
from __future__ import annotations

import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

import numpy as np

from .base import ActionLog, ADAgent

try:
    import psutil  # type: ignore
except Exception:  # pragma: no cover
    psutil = None


# ================================================================= 2. MiniZenith
class MiniZenith(ADAgent):
    """
    Agent-level scaling. The global Zenith adds whole sub-organizers; MiniZenith adds lanes to ONE agent.

        gifting_agent        <- the original, behind its FIFO lock
        gifting_agent@mz1    <- isolated duplicate: own instance, own tools, own lock
        gifting_agent@mz2

    * spawn: a request waited > `wait_ms` for an agent's lock (seen as it gets the lock, or by tick()
      looking at the oldest waiter still in the queue)
    * routing: each request takes the least-loaded lane (free first, then shortest queue)
    * retire: a duplicate idle for `idle_s` is removed
    * duplicates share the session state through Journe, so they are safe for different conversations;
      the same conversation is still serialised by its session lock
    """
    name, group = "mini_zenith", "Mini Zenith"

    def __init__(self, log: ActionLog, runtime, agent_locks, wait_ms: float = 500.0, max_dups: int = 2,
                 idle_s: float = 120.0, cooldown_s: float = 2.0):
        super().__init__(log)
        self.runtime, self.locks = runtime, agent_locks
        self.wait_ms, self.max_dups, self.idle_s, self.cooldown_s = wait_ms, max_dups, idle_s, cooldown_s
        self.dups: Dict[str, Dict[str, Dict[str, Any]]] = {}
        self._last_spawn: Dict[str, float] = {}
        self._seq: Dict[str, int] = {}
        self._lock = threading.Lock()
        self.stats = {"spawned": 0, "retired": 0, "routed_to_duplicate": 0}
        self.listeners: List[Callable[..., Any]] = []   # Dynamic Verse StateSyncer: called on every spawn

    @staticmethod
    def base_of(lane: str) -> str:
        return lane.split("@", 1)[0]

    def lane(self, agent_id: str, agent) -> Tuple[str, Any]:
        with self._lock:
            dups = dict(self.dups.get(agent_id, {}))
        if not dups:
            return agent_id, agent
        lanes = [(agent_id, agent)] + [(k, d["agent"]) for k, d in dups.items()]

        def load(item):
            ld = self.locks.load(item[0])
            return (int(ld["busy"]) + ld["waiting"], 0 if item[0] == agent_id else 1)

        key, inst = min(lanes, key=load)
        if key != agent_id:
            with self._lock:
                d = self.dups.get(agent_id, {}).get(key)
                if d:
                    d["last_used"], d["runs"] = time.time(), d["runs"] + 1
                    self.stats["routed_to_duplicate"] += 1
        return key, inst

    def observe(self, agent_id: str, waited_ms: float, lane: str = "") -> Optional[Dict[str, Any]]:
        if waited_ms > self.wait_ms:
            return self.spawn(agent_id, f"a request waited {waited_ms:.0f} ms for {lane or agent_id}")
        return None

    def spawn(self, agent_id: str, reason: str) -> Optional[Dict[str, Any]]:
        now = time.time()
        with self._lock:
            dups = self.dups.setdefault(agent_id, {})
            if len(dups) >= self.max_dups or now - self._last_spawn.get(agent_id, 0) < self.cooldown_s:
                return None
            inst = self.runtime.spawn(agent_id)
            if inst is None:
                return None
            self._seq[agent_id] = self._seq.get(agent_id, 0) + 1
            key = f"{agent_id}@mz{self._seq[agent_id]}"
            dups[key] = {"agent": inst, "created": now, "last_used": now, "runs": 0}
            self._last_spawn[agent_id] = now
            self.stats["spawned"] += 1
            n = len(dups)
        e = self.act("mini_zenith_spawned", f"MiniZenith spawned {key}: {reason} (> {self.wait_ms:.0f} ms)",
                     "SCALE_UP", target_agent=agent_id, duplicate=key, lanes=n + 1, reason=reason)
        for fn in list(self.listeners):
            try:
                fn(agent_id, key, inst)
            except Exception as exc:  # a listener must never stop a scale-up
                print(f"[edge_si] mini zenith listener failed: {exc}")
        return e

    def tick(self) -> List[Dict[str, Any]]:
        out = []
        for agent_id in [a for a in self.locks.summary() if "@" not in a]:
            with self._lock:
                lanes = [agent_id] + list(self.dups.get(agent_id, {}))
            loads = [self.locks.load(k) for k in lanes]
            oldest = max(ld["oldest_wait_ms"] for ld in loads)
            if oldest > self.wait_ms and all(ld["busy"] for ld in loads):
                e = self.spawn(agent_id, f"oldest queued request has waited {oldest:.0f} ms")
                if e:
                    out.append(e)
        now = time.time()
        for agent_id, dups in list(self.dups.items()):
            for key, d in list(dups.items()):
                ld = self.locks.load(key)
                if now - d["last_used"] >= self.idle_s and not ld["busy"] and not ld["waiting"]:
                    with self._lock:
                        dups.pop(key, None)
                        self.stats["retired"] += 1
                    out.append(self.act("mini_zenith_retired", f"MiniZenith retired {key} after "
                                        f"{now - d['last_used']:.0f}s idle ({d['runs']} runs)", "SCALE_DOWN",
                                        target_agent=agent_id, duplicate=key, runs=d["runs"]))
        return out

    def refresh(self) -> None:
        """After the model layer is swapped, rebuild duplicates so they use the new LLM."""
        with self._lock:
            for agent_id, dups in self.dups.items():
                for d in dups.values():
                    d["agent"] = self.runtime.spawn(agent_id) or d["agent"]

    def status(self) -> Dict[str, Any]:
        with self._lock:
            lanes = {a: [{"lane": k, "runs": d["runs"], "idle_s": round(time.time() - d["last_used"], 1)}
                         for k, d in dups.items()] for a, dups in self.dups.items() if dups}
        return {**super().status(), **self.stats, "wait_ms_limit": self.wait_ms, "max_duplicates": self.max_dups,
                "duplicates": lanes}


# =============================================================== 5. CPUVGovernor
class CPUVGovernor(ADAgent):
    """CPU >= `throttle_pct`: halve the TokenMinimizer budget, keep 1 recent turn, halve the LLM's output
    window. CPU < `restore_pct`: put everything back (hysteresis, so it does not flap)."""
    name, group = "cpuv_governor", "Mini Zenith"

    def __init__(self, log: ActionLog, minimizer, llm_getter: Callable[[], Any], throttle_pct: float = 85.0,
                 restore_pct: float = 70.0, cpu_reader: Optional[Callable[[], Optional[float]]] = None):
        super().__init__(log)
        self.minimizer, self.llm_getter = minimizer, llm_getter
        self.throttle_pct, self.restore_pct = throttle_pct, restore_pct
        self.cpu_reader = cpu_reader or self._psutil_cpu
        self.saved: Optional[Dict[str, Any]] = None
        self.last_cpu: Optional[float] = None

    @staticmethod
    def _psutil_cpu() -> Optional[float]:
        return psutil.cpu_percent(interval=None) if psutil is not None else None

    @property
    def throttled(self) -> bool:
        return self.saved is not None

    def throttle(self, cpu: float) -> Dict[str, Any]:
        m, llm = self.minimizer, self.llm_getter()
        self.saved = {"budget": m.budget, "keep_last_turns": m.keep_last_turns,
                      "max_message_tokens": getattr(m, "max_message_tokens", None),
                      "llm": llm, "max_tokens": getattr(llm, "max_tokens", None)}
        m.budget = max(256, int(m.budget * 0.5))
        m.keep_last_turns = 1
        if self.saved["max_message_tokens"]:
            m.max_message_tokens = max(64, int(self.saved["max_message_tokens"] * 0.5))
        if self.saved["max_tokens"]:
            llm.max_tokens = max(128, int(self.saved["max_tokens"] * 0.5))
        return self.act("llm_throttled", f"Throttled LLM: CPU {cpu:.0f}% >= {self.throttle_pct:.0f}%, context "
                        f"budget {self.saved['budget']} -> {m.budget} tokens, output "
                        f"{self.saved['max_tokens']} -> {getattr(llm, 'max_tokens', None)} tokens", "THROTTLE",
                        cpu_pct=cpu, context_budget=m.budget, llm_max_tokens=getattr(llm, "max_tokens", None))

    def restore(self, cpu: float) -> Dict[str, Any]:
        s, m = self.saved or {}, self.minimizer
        m.budget, m.keep_last_turns = s["budget"], s["keep_last_turns"]
        if s.get("max_message_tokens"):
            m.max_message_tokens = s["max_message_tokens"]
        if s.get("max_tokens") and s.get("llm") is not None:
            s["llm"].max_tokens = s["max_tokens"]
        self.saved = None
        return self.act("llm_restored", f"Restored LLM: CPU back to {cpu:.0f}% (< {self.restore_pct:.0f}%), "
                        f"context budget {m.budget} tokens", "RESTORE", cpu_pct=cpu, context_budget=m.budget)

    def tick(self) -> List[Dict[str, Any]]:
        cpu = self.cpu_reader()
        if cpu is None:
            return []
        self.last_cpu = cpu
        if not self.throttled and cpu >= self.throttle_pct:
            return [self.throttle(cpu)]
        if self.throttled and cpu < self.restore_pct:
            return [self.restore(cpu)]
        return []

    def status(self) -> Dict[str, Any]:
        return {**super().status(), "throttled": self.throttled, "last_cpu_pct": self.last_cpu,
                "throttle_pct": self.throttle_pct, "restore_pct": self.restore_pct,
                "context_budget": self.minimizer.budget}


# ============================================================== 6. CacheOptimizer
class CacheOptimizer(ADAgent):
    """Background pruning of the semantic vector cache: older than `max_age_s`, or 0 hits after `grace_s`."""
    name, group = "cache_optimizer", "Mini Zenith"

    def __init__(self, log: ActionLog, cache, max_age_s: float = 3600.0, grace_s: float = 600.0,
                 interval_s: float = 300.0):
        super().__init__(log)
        self.cache, self.max_age_s, self.grace_s, self.interval_s = cache, max_age_s, grace_s, interval_s
        self._last_run = time.time()
        self.pruned = 0

    def prune(self) -> Optional[Dict[str, Any]]:
        self._last_run = now = time.time()
        old, cold = [], []
        for e in list(self.cache.entries()):
            age = now - e.created_at
            if age > self.max_age_s:
                old.append(e.id)
            elif e.hits == 0 and age > self.grace_s:
                cold.append(e.id)
        n = sum(int(self.cache.remove(i)) for i in old + cold)
        if not n:
            return None
        self.pruned += n
        return self.act("cache_pruned", f"Pruned {n} cache entries ({len(old)} older than "
                        f"{self.max_age_s / 3600:.0f} h, {len(cold)} never hit)", "PRUNE",
                        pruned=n, too_old=len(old), zero_hits=len(cold), remaining=len(self.cache))

    def tick(self) -> List[Dict[str, Any]]:
        if time.time() - self._last_run < self.interval_s:
            return []
        e = self.prune()
        return [e] if e else []

    def status(self) -> Dict[str, Any]:
        return {**super().status(), "entries": len(self.cache), "pruned_total": self.pruned,
                "max_age_s": self.max_age_s, "zero_hit_grace_s": self.grace_s,
                "next_run_in_s": max(0, round(self.interval_s - (time.time() - self._last_run)))}


# ================================================================= 7. DBSharder
class DBSharder(ADAgent):
    """
    Mock sharding: categories are packed into `n_shards` shards (largest category first, onto the
    lightest shard), so a category search scans one shard instead of the whole catalog.
    `simulate()` shows it on a synthetic 1000-product catalog; the live catalog is sharded the same way.
    """
    name, group = "db_sharder", "Mini Zenith"

    def __init__(self, log: ActionLog, products, embedder, n_shards: int = 10):
        super().__init__(log)
        self.products, self.embedder, self.n_shards = products, embedder, n_shards
        self.shards: List[Dict[str, Any]] = []
        self.cat_to_shard: Dict[str, int] = {}
        self._vecs: Dict[str, np.ndarray] = {}
        self.build(log_it=False)

    @staticmethod
    def plan(categories: Dict[str, int], n_shards: int) -> Tuple[List[List[str]], Dict[str, int]]:
        shards: List[List[str]] = [[] for _ in range(max(1, n_shards))]
        load = [0] * len(shards)
        where: Dict[str, int] = {}
        for cat, n in sorted(categories.items(), key=lambda kv: (-kv[1], kv[0])):
            i = min(range(len(shards)), key=lambda j: (load[j], j))
            shards[i].append(cat)
            load[i] += n
            where[cat] = i
        return shards, where

    def build(self, log_it: bool = True) -> Optional[Dict[str, Any]]:
        cats: Dict[str, int] = {}
        for p in self.products.all():
            cats[p.category] = cats.get(p.category, 0) + 1
        plan, self.cat_to_shard = self.plan(cats, self.n_shards)
        self.shards = [{"id": i, "categories": c,
                        "products": [p.id for p in self.products.all() if p.category in c]} for i, c in enumerate(plan)]
        self._vecs = {p.id: self.embedder.embed(p.search_text()) for p in self.products.all()}
        if not log_it:
            return None
        used = sum(1 for s in self.shards if s["products"])
        return self.act("catalog_sharded", f"Sharded the catalog: {len(self.products)} products, {len(cats)} "
                        f"categories into {used} of {self.n_shards} shards", "SHARD",
                        shards=[{"id": s["id"], "categories": s["categories"], "products": len(s["products"])}
                                for s in self.shards])

    def search(self, query: str, category: Optional[str] = None, k: int = 5) -> Dict[str, Any]:
        t0 = time.perf_counter()
        if category is not None and category in self.cat_to_shard:
            sid = self.cat_to_shard[category]
            ids = [i for i in self.shards[sid]["products"] if self.products.get(i).category == category]
            scanned = [sid]
        else:
            ids, scanned = [i for s in self.shards for i in s["products"]], [s["id"] for s in self.shards if s["products"]]
        q = self.embedder.embed(query)
        ranked = sorted(ids, key=lambda i: -float(self._vecs[i] @ q))[:k]
        return {"query": query, "category": category, "shards_scanned": scanned, "rows_scanned": len(ids),
                "results": [self.products.get(i).to_dict() for i in ranked],
                "ms": round((time.perf_counter() - t0) * 1000, 3)}

    def simulate(self, n_products: int = 1000, n_categories: int = 10, queries: int = 200, dim: int = 128,
                 seed: int = 7) -> Dict[str, Any]:
        """Synthetic catalog: full scan vs. one-shard scan for category searches."""
        rng = np.random.default_rng(seed)
        cats = rng.integers(0, n_categories, n_products)
        vecs = rng.standard_normal((n_products, dim)).astype(np.float32)
        vecs /= np.linalg.norm(vecs, axis=1, keepdims=True)
        counts = {f"cat-{c}": int((cats == c).sum()) for c in range(n_categories)}
        plan, where = self.plan(counts, self.n_shards)
        shard_rows = {i: np.where(np.isin(cats, [int(c.split('-')[1]) for c in plan[i]]))[0] for i in range(len(plan))}
        shard_mats = {i: vecs[r] for i, r in shard_rows.items()}
        qs = rng.standard_normal((queries, dim)).astype(np.float32)
        qcat = rng.integers(0, n_categories, queries)
        t0 = time.perf_counter()
        for q, c in zip(qs, qcat):
            sims = vecs @ q
            sims[cats != c] = -9
            np.argpartition(-sims, 5)[:5]
        full_ms = (time.perf_counter() - t0) * 1000
        t0 = time.perf_counter()
        rows = 0
        for q, c in zip(qs, qcat):
            sid = where[f"cat-{c}"]
            m = shard_mats[sid]
            rows += len(m)
            sims = m @ q
            np.argpartition(-sims, min(5, len(sims) - 1))[:5]
        shard_ms = (time.perf_counter() - t0) * 1000
        out = {"products": n_products, "shards": len(plan), "queries": queries,
               "rows_per_query_full": n_products, "rows_per_query_sharded": round(rows / queries, 1),
               "full_scan_ms": round(full_ms, 2), "sharded_ms": round(shard_ms, 2),
               "rows_saved_pct": round(100 * (1 - rows / queries / n_products), 1),
               "shard_sizes": [int(len(r)) for r in shard_rows.values()]}
        self.act("shard_simulation", f"Sharded a mock {n_products}-product catalog into {len(plan)} shards: "
                 f"{out['rows_per_query_sharded']:.0f} rows scanned per search instead of {n_products}", "SHARD", **out)
        return out

    def status(self) -> Dict[str, Any]:
        return {**super().status(), "n_shards": self.n_shards,
                "shards": [{"id": s["id"], "categories": s["categories"], "products": len(s["products"])}
                           for s in self.shards]}
