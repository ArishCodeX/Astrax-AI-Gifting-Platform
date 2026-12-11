"""
ONE shared, bounded thread pool for the TaskPrioritizer DAG (P1 Phase 3: fix thread explosion).

Before: every request with a parallel DAG level created its own ThreadPoolExecutor, so N concurrent
requests meant up to N x dag_max_parallel new threads (and thread start-up cost on every request).
Now: the whole process has one ThreadPoolExecutor(max_workers=EDGE_SI_DAG_POOL_WORKERS, default 10).
Requests share it; a request still runs at most `dag_max_parallel` of its own nodes at once (the next
node is submitted when one finishes), so one big DAG can't take every worker.

Deadlock rule: a DAG node must never submit work to this pool and wait for it (nodes run agents, which
don't). The request thread that waits is never a pool thread.
"""
from __future__ import annotations

import threading
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from typing import Any, Callable, Dict, Iterator, List, Tuple


class SharedDagPool:
    def __init__(self, max_workers: int = 10):
        self.max_workers = max(1, int(max_workers))
        self._ex = ThreadPoolExecutor(max_workers=self.max_workers, thread_name_prefix="dag-shared")
        self._guard = threading.Lock()
        self.stats = {"submitted": 0, "completed": 0, "active": 0, "peak_active": 0}

    def _wrap(self, fn: Callable[..., Any], label: str = "") -> Callable[..., Any]:
        def run(*args: Any) -> Any:
            th = threading.current_thread()
            base = th.name
            if label:                       # e.g. "dag-l0@dag-shared_3" while it runs a level-0 node
                th.name = f"{label}@{base}"
            with self._guard:
                self.stats["active"] += 1
                self.stats["peak_active"] = max(self.stats["peak_active"], self.stats["active"])
            try:
                return fn(*args)
            finally:
                with self._guard:
                    self.stats["active"] -= 1
                    self.stats["completed"] += 1
                th.name = base
        return run

    def run_bounded(self, calls: List[Tuple[Any, Callable[..., Any], tuple]], limit: int,
                    label: str = "") -> Iterator[Tuple[Any, Any]]:
        """Run calls [(key, fn, args), ...] on the shared pool, at most `limit` at a time for THIS caller.
        Yields (key, result) in completion order; an exception in a call is raised here."""
        pending = list(calls)
        running: Dict[Future, Any] = {}
        limit = max(1, int(limit))

        def submit_next() -> None:
            key, fn, args = pending.pop(0)
            with self._guard:
                self.stats["submitted"] += 1
            running[self._ex.submit(self._wrap(fn, label), *args)] = key

        while pending and len(running) < limit:
            submit_next()
        while running:
            done, _ = wait(list(running), return_when=FIRST_COMPLETED)
            for fut in done:
                key = running.pop(fut)
                if pending:
                    submit_next()
                yield key, fut.result()

    def status(self) -> Dict[str, Any]:
        with self._guard:
            s = dict(self.stats)
        q = getattr(self._ex, "_work_queue", None)
        return {"max_workers": self.max_workers, "threads": len(getattr(self._ex, "_threads", ())),
                "queued": q.qsize() if q is not None else None, **s}


_POOLS: Dict[int, SharedDagPool] = {}
_POOLS_GUARD = threading.Lock()


def shared_dag_pool(max_workers: int = 10) -> SharedDagPool:
    """The process-wide pool (one per size; in production there is one engine, so exactly one pool)."""
    with _POOLS_GUARD:
        pool = _POOLS.get(max_workers)
        if pool is None:
            pool = _POOLS[max_workers] = SharedDagPool(max_workers)
        return pool
