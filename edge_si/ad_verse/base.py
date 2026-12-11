"""Shared pieces of the AD Verse: the agent base class and the ad_verse ledger writer."""
from __future__ import annotations

import threading
import time
from collections import deque
from typing import Any, Deque, Dict, List, Optional


class ActionLog:
    """Every AD Verse action is one `ad_verse` block in the Treewinder ledger (and a short in-memory feed)."""
    KIND = "ad_verse"

    def __init__(self, treewinder, keep: int = 200, kind: str = "", link_requests: bool = True):
        self.treewinder = treewinder
        self.kind = kind or self.KIND
        # False: the request id goes in the payload, so a request's own receipt still starts with its route block
        self.link_requests = link_requests
        self.recent: Deque[Dict[str, Any]] = deque(maxlen=keep)
        self._lock = threading.Lock()
        self.count = 0

    def write(self, agent: str, action: str, summary: str, verdict: str = "ACTION", *,
              request_id: str = "-", session_id: str = "-", **details: Any) -> Dict[str, Any]:
        payload = {"agent": agent, "action": action, "summary": summary, "ts": time.time(), **details}
        if not self.link_requests and request_id != "-":
            payload["for_request"], request_id = request_id, "-"
        blk = self.treewinder.record_event(self.kind, payload, request_id=request_id, session_id=session_id or "-",
                                           agent_id=agent, verdict=verdict)
        entry = {**payload, "verdict": verdict, "ledger_block": {"index": blk.index, "hash": blk.hash}}
        with self._lock:
            self.recent.append(entry)
            self.count += 1
        return entry


class ADAgent:
    """An AD Verse infrastructure agent. `group` is its sub-verse: Claritus 2.0, Mini Zenith or Flourish."""
    name = "ad_agent"
    group = "-"

    def __init__(self, log: ActionLog):
        self.log = log
        self.actions = 0
        self.last_action: Optional[Dict[str, Any]] = None

    def act(self, action: str, summary: str, verdict: str = "ACTION", **details: Any) -> Dict[str, Any]:
        e = self.log.write(self.name, action, summary, verdict, **details)
        self.actions += 1
        self.last_action = {"action": action, "summary": summary, "ts": e["ts"]}
        return e

    def tick(self) -> List[Dict[str, Any]]:
        """One periodic pass. Returns the actions taken (each already in the ledger)."""
        return []

    def status(self) -> Dict[str, Any]:
        return {"actions": self.actions, "last_action": self.last_action}
