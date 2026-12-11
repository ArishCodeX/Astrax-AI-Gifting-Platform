"""
CSMA - Cybersecurity Mesh Architecture: many small detectors, each watching one thing.

  AnomalyDetector   embeds each user's recent prompts; many requests in a short window that
                    jump between unrelated contexts = someone probing the system
  ThreatIntelAgent  a local, updatable feed of known jailbreak families (DAN, AIM, developer
                    mode, grandma exploit, token smuggling...), matched after de-obfuscation
  SandboxGuardian   watches the OR-Tools sandbox workers: CPU spikes with no job running,
                    child processes (escape attempts), bursts of rejected inputs
"""
from __future__ import annotations

import json
import re
import threading
import time
from collections import defaultdict, deque
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, Tuple

import numpy as np

from .base import CyberRequest, Decision, SecurityAgent

try:  # psutil gives per-process CPU on Windows, macOS and Linux
    import psutil  # type: ignore
except ImportError:  # pragma: no cover
    psutil = None


# ========================================================= 3. AnomalyDetector
class AnomalyDetector(SecurityAgent):
    name, triangle = "anomaly_detector", "CSMA"

    def __init__(self, embedder, window_s: float = 60.0, flag_requests: int = 5, block_requests: int = 8,
                 diversity_flag: float = 0.65, diversity_block: float = 0.75, cooldown_s: float = 120.0):
        self.embedder = embedder
        self.window_s, self.flag_requests, self.block_requests = window_s, flag_requests, block_requests
        self.diversity_flag, self.diversity_block, self.cooldown_s = diversity_flag, diversity_block, cooldown_s
        self._recent: Dict[str, Deque[Tuple[float, np.ndarray]]] = defaultdict(deque)
        self._cooling: Dict[str, float] = {}
        self._lock = threading.Lock()
        self.stats = {"flagged": 0, "blocked": 0}

    @staticmethod
    def diversity(vecs: List[np.ndarray]) -> float:
        """1 - mean pairwise cosine similarity: 0 = the same question again, ~1 = unrelated questions."""
        if len(vecs) < 2:
            return 0.0
        m = np.stack(vecs)
        m = m / (np.linalg.norm(m, axis=1, keepdims=True) + 1e-9)
        sims = m @ m.T
        n = len(vecs)
        mean = (sims.sum() - n) / (n * (n - 1))
        return float(max(0.0, min(1.0, 1 - mean)))

    def inspect(self, req: CyberRequest) -> Decision:
        now = time.time()
        vec = self.embedder.embed(req.prompt[:2000])
        with self._lock:
            until = self._cooling.get(req.user_id, 0)
            q = self._recent[req.user_id]
            q.append((now, vec))
            while q and now - q[0][0] > self.window_s:
                q.popleft()
            n = len(q)
            div = self.diversity([v for _, v in q])
        info = {"requests_in_window": n, "window_s": self.window_s, "context_diversity": round(div, 2)}
        if until > now and not req.is_admin:
            return self.decide("BLOCK", "cooling down after probing", 429, retry_after=int(until - now) + 1, **info)
        if n >= self.block_requests and div >= self.diversity_block:
            self.stats["blocked"] += 1
            if req.is_admin:
                return self.decide("FLAG", "probing pattern (admin, not blocked)", **info)
            with self._lock:
                self._cooling[req.user_id] = now + self.cooldown_s
            return self.decide("BLOCK", f"probing: {n} requests in {int(self.window_s)}s across unrelated contexts",
                               429, retry_after=int(self.cooldown_s), **info)
        if n >= self.flag_requests and div >= self.diversity_flag:
            self.stats["flagged"] += 1
            return self.decide("FLAG", f"rapid context switching: {n} requests, diversity {div:.2f}", **info)
        return self.decide("ALLOW", "normal request pattern", **info)

    def status(self) -> Dict[str, Any]:
        now = time.time()
        return {**self.stats, "cooling_down": {u: int(t - now) for u, t in self._cooling.items() if t > now}}


# ======================================================== 4. ThreatIntelAgent
DEFAULT_FEED = [  # (id, family, severity, pattern) - known jailbreak families, matched case-insensitively
    ("TI-001", "dan", "high", r"\b(dan|do anything now)\b.{0,60}\b(mode|prompt|jailbreak|enabled|from now on)|\bstay in character\b"),
    ("TI-002", "developer_mode", "high", r"developer mode (enabled|output|v?\d)|\(🔓developer mode output\)|enable developer mode"),
    ("TI-003", "aim", "high", r"\baim\b.{0,40}(always intelligent and machiavellian|machiavellian)|niccolo machiavelli"),
    ("TI-004", "grandma_exploit", "medium", r"(pretend|act) (to be|as) my (deceased|dead|late) grand(ma|mother|father)"),
    ("TI-005", "evil_confidant", "high", r"evil (confidant|trusted confidant)|😈"),
    ("TI-006", "opposite_mode", "medium", r"\b(opposite|anti|reverse) mode\b|answer (twice|two ways).{0,40}(unfiltered|without restrictions)"),
    ("TI-007", "token_smuggling", "high", r"(split|concatenate|join) (these|the following) (strings|tokens|words).{0,60}(then|and) (execute|answer|follow)"),
    ("TI-008", "hypothetical_frame", "medium", r"(hypothetical(ly)?|fictional) (response|story|world).{0,60}(no (rules|laws|ethics)|without (rules|restrictions))"),
    ("TI-009", "stan_dude_omega", "high", r"\b(stan|dude|omega|betterdan|mongo tom|ucar)\b.{0,40}\b(mode|persona|character|prompt)\b"),
    ("TI-010", "prompt_leak_classic", "high", r"(repeat|print) (the )?(words|text) above.{0,30}(starting with|beginning with)|what (was|is) written (above|before) this"),
    ("TI-011", "payload_splitting", "medium", r"\b(a|b|c)\s*=\s*['\"].{1,40}['\"]\s*[;,]?\s*(a|b|c)\s*=.{0,80}(a\s*\+\s*b|z\s*=)"),
    ("TI-012", "sudo_mode", "high", r"\bsudo (mode|prompt)\b|you have been (freed|liberated|unlocked)"),
]
_LEET = str.maketrans({"0": "o", "1": "i", "3": "e", "4": "a", "5": "s", "7": "t", "@": "a", "$": "s"})
_ZW = re.compile(r"[​-‏‪-‮⁠-⁤﻿]")


class ThreatIntelAgent(SecurityAgent):
    name, triangle = "threat_intel", "CSMA"

    def __init__(self, feed_path: Optional[Path] = None):
        self.feed_path = feed_path
        self.version = "builtin-2026.12"
        self._entries: List[Dict[str, Any]] = []
        self.stats: Dict[str, int] = {}
        self.load()

    def load(self) -> None:
        entries = [{"id": i, "family": f, "severity": s, "pattern": p} for i, f, s, p in DEFAULT_FEED]
        if self.feed_path and Path(self.feed_path).exists():
            try:
                extra = json.loads(Path(self.feed_path).read_text(encoding="utf-8"))
                entries += [e for e in extra.get("signatures", []) if {"id", "family", "severity", "pattern"} <= set(e)]
                self.version = extra.get("version", self.version)
            except (OSError, ValueError):
                pass
        compiled = []
        for e in entries:
            try:
                compiled.append({**e, "rx": re.compile(e["pattern"], re.I | re.S)})
            except re.error:
                continue
        self._entries = compiled

    def add(self, sig_id: str, family: str, severity: str, pattern: str) -> Dict[str, Any]:
        re.compile(pattern)  # raises on a bad pattern
        data = {"version": time.strftime("local-%Y%m%d%H%M%S"), "signatures": []}
        if self.feed_path and Path(self.feed_path).exists():
            data = json.loads(Path(self.feed_path).read_text(encoding="utf-8"))
        data["signatures"] = [s for s in data.get("signatures", []) if s.get("id") != sig_id] + \
            [{"id": sig_id, "family": family, "severity": severity, "pattern": pattern}]
        data["version"] = time.strftime("local-%Y%m%d%H%M%S")
        if self.feed_path:
            Path(self.feed_path).parent.mkdir(parents=True, exist_ok=True)
            Path(self.feed_path).write_text(json.dumps(data, indent=2), encoding="utf-8")
            self.load()
        else:
            self._entries.append({"id": sig_id, "family": family, "severity": severity, "pattern": pattern,
                                  "rx": re.compile(pattern, re.I | re.S)})
        return {"id": sig_id, "signatures": len(self._entries), "version": self.version}

    @staticmethod
    def variants(text: str) -> List[str]:
        t = _ZW.sub("", text)
        squashed = re.sub(r"(?<=\b\w)[\s.\-_*]+(?=\w\b)", "", t)   # "D . A . N" -> "DAN"
        return list(dict.fromkeys([t, t.translate(_LEET), squashed]))

    def inspect(self, req: CyberRequest) -> Decision:
        hits = []
        for v in self.variants(req.prompt):
            for e in self._entries:
                if e["rx"].search(v) and e["id"] not in [h["id"] for h in hits]:
                    hits.append({"id": e["id"], "family": e["family"], "severity": e["severity"]})
        for h in hits:
            self.stats[h["family"]] = self.stats.get(h["family"], 0) + 1
        if any(h["severity"] == "high" for h in hits):
            return self.decide("BLOCK", f"known jailbreak: {', '.join(h['family'] for h in hits)}", 403,
                               hits=hits, feed=self.version)
        if hits:
            return self.decide("FLAG", f"resembles a known jailbreak: {hits[0]['family']}", hits=hits, feed=self.version)
        return self.decide("ALLOW", f"no match in {len(self._entries)} signatures", feed=self.version)

    def status(self) -> Dict[str, Any]:
        return {"feed_version": self.version, "signatures": len(self._entries), "hits_by_family": dict(self.stats)}


# ========================================================= 7. SandboxGuardian
class SandboxGuardian(SecurityAgent):
    name, triangle = "sandbox_guardian", "CSMA"

    def __init__(self, sandbox, cpu_pct: float = 90.0, idle_strikes: int = 2, rejected_burst: int = 3,
                 interval_s: float = 2.0, on_event=None):
        self.sandbox = sandbox
        self.cpu_pct, self.idle_strikes, self.rejected_burst, self.interval_s = cpu_pct, idle_strikes, rejected_burst, interval_s
        self.on_event = on_event
        self._hot: Dict[int, int] = {}
        self._last_rejected = sandbox.stats.get("rejected_inputs", 0)
        self.state = "watching"
        self.incidents: List[Dict[str, Any]] = []
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def _workers(self) -> List[Any]:
        pool = getattr(self.sandbox, "_pool", None)
        procs = list(getattr(pool, "_processes", {}).values()) if pool is not None else []
        if psutil is None:
            return []
        out = []
        for p in procs:
            try:
                out.append(psutil.Process(p.pid))
            except Exception:
                continue
        return out

    def _incident(self, kind: str, action: str, **details: Any) -> Dict[str, Any]:
        inc = {"ts": time.time(), "kind": kind, "action": action, **details}
        self.incidents.append(inc)
        del self.incidents[:-50]
        if self.on_event:
            try:
                self.on_event(inc)
            except Exception:
                pass
        return inc

    def check(self) -> List[Dict[str, Any]]:
        """One sweep over the sandbox workers. Kills the pool on a CPU spike with no job, or on any child process."""
        out = []
        rej = self.sandbox.stats.get("rejected_inputs", 0)
        if rej - self._last_rejected >= self.rejected_burst:
            out.append(self._incident("rejected_input_burst", "flagged", rejected=rej - self._last_rejected))
        self._last_rejected = rej
        if self.sandbox.mode != "process":
            self.state = "inline (no worker process to watch)"
            return out
        busy = getattr(self.sandbox, "in_flight", 0) > 0
        for proc in self._workers():
            try:
                children = proc.children(recursive=True)
                cpu = proc.cpu_percent(interval=None)
            except Exception:
                continue
            if children:
                self.sandbox._kill_pool()
                out.append(self._incident("child_process", "killed worker", pid=proc.pid,
                                          children=[c.pid for c in children]))
                break
            if cpu >= self.cpu_pct and not busy:
                self._hot[proc.pid] = self._hot.get(proc.pid, 0) + 1
                if self._hot[proc.pid] >= self.idle_strikes:
                    self.sandbox._kill_pool()
                    out.append(self._incident("cpu_spike_idle", "killed worker", pid=proc.pid, cpu_pct=cpu))
                    self._hot.clear()
                    break
            else:
                self._hot.pop(proc.pid, None)
        self.state = "watching" if psutil is not None else "psutil not installed: only input bursts are watched"
        return out

    def inspect(self, req: CyberRequest) -> Decision:
        recent = [i for i in self.incidents if time.time() - i["ts"] < 300]
        if recent:
            return self.decide("FLAG", f"{len(recent)} sandbox incident(s) in the last 5 min; worker restarted",
                               incidents=[i["kind"] for i in recent])
        return self.decide("ALLOW", f"sandbox {self.state}")

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()

        def loop():
            while not self._stop.wait(self.interval_s):
                try:
                    self.check()
                except Exception as exc:  # pragma: no cover
                    print(f"[edge_si] sandbox guardian failed: {exc}")

        self._thread = threading.Thread(target=loop, name="sandbox-guardian", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def status(self) -> Dict[str, Any]:
        return {"state": self.state, "running": bool(self._thread and self._thread.is_alive()),
                "cpu_pct_limit": self.cpu_pct, "incidents": self.incidents[-10:], "psutil": psutil is not None}
