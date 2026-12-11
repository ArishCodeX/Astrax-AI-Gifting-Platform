"""
InternalMesh (SASE): no internal call without a signed, short-lived token.

    sub-organizer ──grant(aud=agent:<id>, scope=agent.run)──► agent.run()   AuthAgent verifies the grant
    agent ──tool token(aud=tool:<name>, scope=tool.call)───► tool          AuthAgent verifies + burns it

* the sub-organizer's grant travels in a context variable, so it is visible only to the
  thread running that request (another request's agent can't borrow it)
* an agent can mint a tool token only while it holds a valid grant FOR ITSELF, so the chain
  organizer -> agent -> tool can't be entered half-way
* tool tokens are single-use (replays fail) and live 10 s; grants live one agent run (300 s)
* every denial is a security_verse block in the ledger
"""
from __future__ import annotations

import contextvars
from contextlib import contextmanager
from typing import Any, Dict, Iterator, Optional

from .sase import InternalTokenError, TokenIssuerAgent
from .zta import AuthAgent

_GRANT: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar("edge_si_internal_grant", default=None)


class InternalMesh:
    def __init__(self, issuer: TokenIssuerAgent, auth: AuthAgent, audit=None, enforce: bool = True):
        self.issuer, self.auth, self.audit, self.enforce = issuer, auth, audit, enforce
        self.stats = {"grants": 0, "tool_tokens": 0, "denied": 0}

    # --------------------------------------------------- organizer -> agent
    @contextmanager
    def grant(self, caller: str, agent_id: str, request_id: str = "-") -> Iterator[str]:
        token = self.issuer.issue(f"organizer:{caller}", f"agent:{agent_id}", "agent.run", request_id)
        self.stats["grants"] += 1
        reset = _GRANT.set(token)
        try:
            yield token
        finally:
            _GRANT.reset(reset)

    def authorize_agent(self, agent_id: str) -> Optional[str]:
        """Returns None if allowed, else the reason. Called by the agent itself as it starts."""
        try:
            self.auth.verify(_GRANT.get(), f"agent:{agent_id}", "agent.run")
            return None
        except InternalTokenError as exc:
            return self._deny("agent_call_denied", agent_id, exc.reason)

    # ------------------------------------------------------ agent -> tool
    def tool_token(self, agent_id: Optional[str], tool: str) -> Optional[str]:
        if not agent_id:
            return None
        try:
            claims = self.auth.verify(_GRANT.get(), f"agent:{agent_id}", "agent.run")
        except InternalTokenError:
            return None
        self.stats["tool_tokens"] += 1
        return self.issuer.issue(f"agent:{agent_id}", f"tool:{tool}", "tool.call", claims.get("req", "-"),
                                 ttl_s=self.issuer.tool_ttl_s)

    def authorize_tool(self, token: Optional[str], tool: str, agent_id: Optional[str]) -> Optional[str]:
        try:
            claims = self.auth.verify(token, f"tool:{tool}", "tool.call", consume=True)
            if agent_id and claims.get("sub") != f"agent:{agent_id}":
                raise InternalTokenError(f"token belongs to {claims.get('sub')}")
            return None
        except InternalTokenError as exc:
            return self._deny("tool_call_denied", f"{agent_id or '?'} -> {tool}", exc.reason)

    def _deny(self, event: str, target: str, reason: str) -> Optional[str]:
        self.stats["denied"] += 1
        if self.audit is not None:
            self.audit.record_event(event, "BLOCK", target=target, reason=reason)
        return reason if self.enforce else None

    def status(self) -> Dict[str, Any]:
        return {"enforce": self.enforce, **self.stats, "issuer": self.issuer.status(), "auth": self.auth.status()}
