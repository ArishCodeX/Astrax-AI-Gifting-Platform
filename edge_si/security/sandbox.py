"""
Tool sandbox - "organizer gives a piece of self-contained environment".

Agent tools (OR-Tools solver, ESG calculator) never run inside the API
process. The sandbox enforces four layers:

  1. ALLOWLIST     only functions registered in SANDBOX_FUNCTIONS can run; the
                   caller passes a *name*, never code or a callable
  2. VALIDATION    inputs go through strict pydantic schemas (types, ranges,
                   id patterns, list sizes, no extra fields) - data only, so
                   nothing in a prompt can turn into executable code
  3. ISOLATION     the function runs in a separate worker process ("spawn"
                   start method: fresh interpreter, no inherited state,
                   secrets removed from its environment)
  4. LIMITS        wall-clock timeout (worker is killed and replaced on
                   timeout); on Linux/macOS also CPU-seconds and memory caps

Output is validated too (must be a JSON-serialisable dict below a size cap).
Mode "inline" (EDGE_SI_SANDBOX_MODE=inline) keeps layers 1, 2 and the output
check but skips the process, for fast unit tests.

Honest scope: this is process-level isolation, not a container or VM. Running
tools in containers/VPCs is Part 7 (DevOps + VPC hosting bots).
"""
from __future__ import annotations

import json
import multiprocessing as mp
import os
import sys
import threading
import time
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeout
from typing import Any, Callable, Dict, List, Optional

from pydantic import BaseModel, ConfigDict, Field, ValidationError

ID_PATTERN = r"^[A-Za-z0-9_\-]{1,32}$"
MAX_OUTPUT_BYTES = 1_000_000
SECRET_ENV_PREFIXES = ("EDGE_SI_JWT_SECRET", "EDGE_SI_LEDGER_KEY", "EDGE_SI_ADMIN_PASSWORD", "EDGE_SI_INTERNAL_TOKEN_KEY",
                       "OPENAI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY", "AWS_", "AZURE_")


class SandboxError(RuntimeError):
    pass


# ------------------------------------------------------------- input schemas
class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ProductIn(_Strict):
    id: str = Field(pattern=ID_PATTERN)
    name: str = Field("", max_length=120)
    category: str = Field("", max_length=40)
    price: float = Field(ge=0, le=10_000_000)
    weight_g: float = Field(0, ge=0, le=1_000_000)
    carbon_saved_g: float = Field(0, ge=0, le=1e9)
    plastic_saved_g: float = Field(0, ge=0, le=1e9)
    value_score: float = Field(0, ge=0, le=100)
    tags: List[str] = Field(default_factory=list, max_length=20)
    stock: int = Field(10**9, ge=0, le=10**12)
    image_url: Optional[str] = Field(None, max_length=500)
    description: str = Field("", max_length=1000)
    maker: str = Field("", max_length=120)


class HamperArgs(_Strict):
    products: List[ProductIn] = Field(max_length=500)
    max_budget: float = Field(gt=0, le=1e9)
    max_weight_g: Optional[float] = Field(None, gt=0, le=1e7)
    min_items: int = Field(3, ge=1, le=20)
    max_items: int = Field(6, ge=1, le=20)
    max_per_category: int = Field(2, ge=1, le=20)
    quantity: int = Field(1, ge=1, le=1_000_000)
    must_include: Optional[List[str]] = Field(None, max_length=20)
    exclude: Optional[List[str]] = Field(None, max_length=500)
    require_tags: Optional[List[str]] = Field(None, max_length=20)
    exclude_tags: Optional[List[str]] = Field(None, max_length=20)
    w_value: float = Field(1.0, ge=0, le=10)
    w_carbon: float = Field(1.0, ge=0, le=10)
    time_limit_s: float = Field(5.0, gt=0, le=10)


class ESGItemIn(_Strict):
    id: str = Field(pattern=ID_PATTERN)
    name: str = Field("", max_length=120)
    carbon_saved_g: float = Field(0, ge=0, le=1e9)
    plastic_saved_g: float = Field(0, ge=0, le=1e9)


class ESGArgs(_Strict):
    items: List[ESGItemIn] = Field(max_length=500)
    quantity: int = Field(1, ge=1, le=1_000_000)


class SleepArgs(_Strict):  # diagnostics: proves the timeout kill works
    seconds: float = Field(ge=0, le=60)


# ---------------------------------------------------------- allowlisted fns
def _run_optimize_hamper(**kw: Any) -> Dict[str, Any]:
    from ..tools.hamper_optimizer import optimize_hamper

    return optimize_hamper(**kw)


def _run_calculate_esg(**kw: Any) -> Dict[str, Any]:
    from ..tools.esg_calculator import calculate_esg

    return calculate_esg(**kw)


def _run_selftest_sleep(seconds: float) -> Dict[str, Any]:
    time.sleep(seconds)
    return {"slept": seconds}


SANDBOX_FUNCTIONS: Dict[str, tuple] = {
    "optimize_hamper": (HamperArgs, _run_optimize_hamper),
    "calculate_esg": (ESGArgs, _run_calculate_esg),
    "selftest_sleep": (SleepArgs, _run_selftest_sleep),
}


# ------------------------------------------------------------ worker process
def _worker_init(cpu_seconds: int, memory_mb: int) -> None:
    for k in list(os.environ):
        if k.startswith(SECRET_ENV_PREFIXES):
            os.environ.pop(k, None)
    if sys.platform != "win32":
        try:
            import resource

            resource.setrlimit(resource.RLIMIT_CPU, (cpu_seconds, cpu_seconds))
            mem = memory_mb * 1024 * 1024
            resource.setrlimit(resource.RLIMIT_AS, (mem, mem))
        except (ImportError, ValueError, OSError):
            pass


def _worker_call(name: str, args: Dict[str, Any]) -> str:
    _, fn = SANDBOX_FUNCTIONS[name]
    return json.dumps(fn(**args))


def _check_output(raw: str) -> Dict[str, Any]:
    if len(raw) > MAX_OUTPUT_BYTES:
        raise SandboxError("tool output too large")
    out = json.loads(raw)
    if not isinstance(out, dict):
        raise SandboxError("tool output must be an object")
    return out


class Sandbox:
    def __init__(self, mode: str = "process", timeout_s: float = 15.0, cpu_seconds: int = 30,
                 memory_mb: int = 2048, workers: int = 2):
        if mode not in ("process", "inline"):
            raise ValueError("sandbox mode must be 'process' or 'inline'")
        self.mode = mode
        self.timeout_s = timeout_s
        self.cpu_seconds = cpu_seconds
        self.memory_mb = memory_mb
        self.workers = workers
        self._pool: Optional[ProcessPoolExecutor] = None
        self._lock = threading.Lock()
        self.stats = {"calls": 0, "rejected_inputs": 0, "timeouts": 0, "errors": 0, "worker_restarts": 0}
        self.on_event: Optional[Callable[[str, Dict[str, Any]], None]] = None  # -> Treewinder security log
        self.in_flight = 0

    def _get_pool(self) -> ProcessPoolExecutor:
        with self._lock:
            if self._pool is None:
                self._pool = ProcessPoolExecutor(
                    max_workers=self.workers, mp_context=mp.get_context("spawn"),
                    initializer=_worker_init, initargs=(self.cpu_seconds, self.memory_mb))
            return self._pool

    def _kill_pool(self) -> None:
        with self._lock:
            pool, self._pool = self._pool, None
        if pool is None:
            return
        for p in list(getattr(pool, "_processes", {}).values()):
            try:
                p.kill()
            except Exception:
                pass
        pool.shutdown(wait=False, cancel_futures=True)
        self.stats["worker_restarts"] += 1

    def _event(self, kind: str, payload: Dict[str, Any]) -> None:
        if self.on_event:
            try:
                self.on_event(kind, payload)
            except Exception:
                pass

    def run(self, name: str, args: Dict[str, Any], timeout_s: Optional[float] = None) -> Dict[str, Any]:
        self.stats["calls"] += 1
        if name not in SANDBOX_FUNCTIONS:
            self.stats["rejected_inputs"] += 1
            self._event("sandbox_rejected", {"function": name, "reason": "not in allowlist"})
            raise SandboxError(f"function '{name}' is not allowed in the sandbox")
        schema, fn = SANDBOX_FUNCTIONS[name]
        try:
            clean = schema.model_validate(args).model_dump()
        except ValidationError as exc:
            self.stats["rejected_inputs"] += 1
            errors = [f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors()[:5]]
            self._event("sandbox_rejected", {"function": name, "reason": "invalid input", "errors": errors})
            raise SandboxError(f"invalid tool input: {errors}") from None

        if self.mode == "inline":
            return _check_output(json.dumps(fn(**clean)))

        t = timeout_s or self.timeout_s
        future = self._get_pool().submit(_worker_call, name, clean)
        self.in_flight += 1   # SandboxGuardian: CPU use is expected only while a job is running
        try:
            return _check_output(future.result(timeout=t))
        except FuturesTimeout:
            self.stats["timeouts"] += 1
            self._kill_pool()
            self._event("sandbox_timeout", {"function": name, "timeout_s": t})
            raise SandboxError(f"tool '{name}' exceeded {t}s and was killed") from None
        except SandboxError:
            raise
        except Exception as exc:  # crashed worker, memory limit, solver error...
            self.stats["errors"] += 1
            if "BrokenProcessPool" in type(exc).__name__:
                self._kill_pool()
            raise SandboxError(f"tool '{name}' failed in sandbox: {type(exc).__name__}: {exc}") from None
        finally:
            self.in_flight -= 1

    def warm_up(self) -> None:
        """Start the worker and import OR-Tools ahead of the first real request (keeps the demo snappy)."""
        if self.mode == "process":
            try:
                self.run("optimize_hamper", {"products": [{"id": "w", "price": 1}], "max_budget": 1, "min_items": 1})
            except SandboxError:
                pass

    def close(self) -> None:
        with self._lock:
            pool, self._pool = self._pool, None
        if pool:
            pool.shutdown(wait=False, cancel_futures=True)
