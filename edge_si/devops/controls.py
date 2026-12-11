"""
Agent controls: the knobs the DevOpsAgent (or a human admin) can turn on a
live agent without restarting the server.

  prompt patches   extra rules appended to the agent's system prompt
                   (e.g. "never exceed the user's budget")
  safe mode        agent-specific hard guardrails from the very first attempt
                   (Gifting: eco-only products, budget clamped to the user's)
  tool lockout     tools disabled until a time; the agent returns a safe
                   "temporarily unavailable" answer flagged for human review
                   instead of calling a misbehaving tool

Every agent instance gets a reference to the shared AgentControls object, so
a change applies to the next request immediately (all sub-organizers).
"""
from __future__ import annotations

import threading
import time
from typing import Any, Dict, List, Optional


class AgentControls:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._patches: Dict[str, List[str]] = {}
        self._safe_mode: Dict[str, float] = {}
        self._tools_disabled_until: Dict[str, float] = {}

    # ------------------------------------------------------------ prompt patches
    def add_prompt_patch(self, agent_id: str, rule: str) -> bool:
        with self._lock:
            rules = self._patches.setdefault(agent_id, [])
            if rule in rules:
                return False
            rules.append(rule)
            return True

    def set_prompt_patches(self, agent_id: str, rules: List[str]) -> None:
        """AD Verse RollbackAgent: restore a previous prompt version."""
        with self._lock:
            if rules:
                self._patches[agent_id] = list(rules)
            else:
                self._patches.pop(agent_id, None)

    def prompt_patches(self, agent_id: str) -> List[str]:
        return list(self._patches.get(agent_id, []))

    # ----------------------------------------------------------------- safe mode
    def set_safe_mode(self, agent_id: str, on: bool = True) -> None:
        with self._lock:
            if on:
                self._safe_mode[agent_id] = time.time()
            else:
                self._safe_mode.pop(agent_id, None)

    def safe_mode(self, agent_id: str) -> bool:
        return agent_id in self._safe_mode

    # -------------------------------------------------------------- tool lockout
    def disable_tools(self, agent_id: str, seconds: float) -> float:
        until = time.time() + seconds
        with self._lock:
            self._tools_disabled_until[agent_id] = until
        return until

    def enable_tools(self, agent_id: str) -> None:
        with self._lock:
            self._tools_disabled_until.pop(agent_id, None)

    def tools_disabled(self, agent_id: str) -> bool:
        until = self._tools_disabled_until.get(agent_id)
        if until is None:
            return False
        if time.time() >= until:  # lockout expired on its own
            self.enable_tools(agent_id)
            return False
        return True

    def tools_disabled_until(self, agent_id: str) -> Optional[float]:
        return self._tools_disabled_until.get(agent_id) if self.tools_disabled(agent_id) else None

    # ------------------------------------------------------------------- reset
    def reset(self, agent_id: str) -> None:
        with self._lock:
            self._patches.pop(agent_id, None)
            self._safe_mode.pop(agent_id, None)
            self._tools_disabled_until.pop(agent_id, None)

    def snapshot(self) -> Dict[str, Any]:
        agents = set(self._patches) | set(self._safe_mode) | set(self._tools_disabled_until)
        return {
            a: {
                "prompt_patches": self.prompt_patches(a),
                "safe_mode": self.safe_mode(a),
                "tools_disabled": self.tools_disabled(a),
                "tools_disabled_until": self.tools_disabled_until(a),
            }
            for a in sorted(agents)
        }
