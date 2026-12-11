"""
Sub-agent runtime.

Every agent in the catalog gets an LLMAgent: its own system prompt, its own
token-minimized context and the shared model layer. Part 3 subclasses this to
add each agent's tools and its own CRAG loop; the Organizer only ever calls
`agent.run(...)`, so nothing upstream changes.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Type

from ..llm.base import LLMClient, LLMMessage
from ..llm.token_minimizer import TokenMinimizer
from .catalog import AgentCatalog, AgentProfile


@dataclass
class AgentResult:
    agent_id: str
    output: str
    provider: str
    model: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    latency_ms: float = 0.0
    used_fallback: bool = False
    context_stats: Dict[str, Any] = field(default_factory=dict)
    data: Dict[str, Any] = field(default_factory=dict)  # structured output (hampers, ESG reports...) from Part 3
    trace: List[Dict[str, Any]] = field(default_factory=list)  # CRAG evaluations -> Treewinder ledger (Part 4)


class LLMAgent:
    controls = None  # Part 7: shared AgentControls (prompt patches, safe mode, tool lockout), set by AgentRuntime
    mesh = None      # Cyber Verse: InternalMesh; when set, the agent runs only with a valid grant for itself
    communicator = None  # Dynamic Verse: CrossAgentCommunicator for direct, real-time agent-to-agent queries

    def __init__(self, profile: AgentProfile, llm: LLMClient, minimizer: TokenMinimizer):
        self.profile = profile
        self.llm = llm
        self.minimizer = minimizer

    def patched(self, prompt: str) -> str:
        """Append any DevOps prompt patches for this agent."""
        rules = self.controls.prompt_patches(self.profile.id) if self.controls else []
        if not rules:
            return prompt
        return prompt + "\n\nOperational rules (added by DevOps after recent failures):\n" + \
            "\n".join(f"- {r}" for r in rules)

    def in_safe_mode(self) -> bool:
        return bool(self.controls and self.controls.safe_mode(self.profile.id))

    @property
    def id(self) -> str:
        return self.profile.id

    def system_prompt(self) -> str:
        p = self.profile
        tools = ", ".join(p.tools) or "none"
        return self.patched(
            f"You are {p.name}, a specialist sub-agent inside the Edge SI multi-agent system for "
            f"B2B eco-friendly corporate gifting. Your job: {p.description} "
            f"Tools you will have: {tools}. Answer only within your specialty, be concise and concrete, "
            "and never invent prices, stock or certificates you were not given; say what data you need instead."
        )

    def denied(self) -> Optional[AgentResult]:
        """Zero trust: verify the caller's internal grant before doing anything."""
        if self.mesh is None:
            return None
        reason = self.mesh.authorize_agent(self.id)
        if reason is None:
            return None
        return AgentResult(agent_id=self.id, output="This request could not be authorised internally and was refused.",
                           provider="cyber_verse", model="-",
                           data={"internal_auth_denied": reason, "needs_human": False, "context_free": False})

    def run(self, task: str, history: Optional[List[LLMMessage]] = None,
            state: Optional[Dict[str, Any]] = None) -> AgentResult:
        refused = self.denied()
        if refused:
            return refused
        ctx = self.minimizer.compress(self.system_prompt(), history or [], task)
        resp = self.llm.chat(ctx.messages, **({"temperature": 0.0} if self.in_safe_mode() else {}))
        return AgentResult(
            agent_id=self.id,
            output=resp.text.strip(),
            provider=resp.provider,
            model=resp.model,
            prompt_tokens=resp.prompt_tokens,
            completion_tokens=resp.completion_tokens,
            latency_ms=resp.latency_ms,
            used_fallback="fallback_reason" in resp.raw,
            context_stats=ctx.stats(),
        )


class AgentRuntime:
    """Holds a live agent instance for every profile in the catalog."""

    def __init__(self, catalog: AgentCatalog, llm: LLMClient, minimizer: TokenMinimizer, controls=None, mesh=None):
        self.catalog = catalog
        self.controls = controls
        self.mesh = mesh
        self.communicator = None
        self.llm = llm
        self.minimizer = minimizer
        self._custom: Dict[str, Type[LLMAgent]] = {}
        self._deps: Dict[str, Dict[str, Any]] = {}
        self._agents: Dict[str, LLMAgent] = {}
        self.sync()

    def register_class(self, agent_id: str, cls: Type[LLMAgent], **deps: Any) -> None:
        """Part 3+: plug in a specialised agent class (tools + CRAG) for an agent id."""
        self._custom[agent_id] = cls
        self._deps[agent_id] = deps
        self.sync()

    def sync(self) -> None:
        self._agents = {
            p.id: self._custom.get(p.id, LLMAgent)(p, self.llm, self.minimizer, **self._deps.get(p.id, {}))
            for p in self.catalog.all()
        }
        for a in self._agents.values():
            a.controls = self.controls
            a.mesh = self.mesh
            a.communicator = getattr(self, "communicator", None)

    def spawn(self, agent_id: str) -> Optional[LLMAgent]:
        """AD Verse MiniZenith: a fresh, isolated instance of one agent (own tools, own state), same profile."""
        p = self.catalog.get(agent_id)
        if p is None:
            return None
        a = self._custom.get(agent_id, LLMAgent)(p, self.llm, self.minimizer, **self._deps.get(agent_id, {}))
        a.controls, a.mesh, a.communicator = self.controls, self.mesh, getattr(self, "communicator", None)
        return a

    def get(self, agent_id: str) -> Optional[LLMAgent]:
        if agent_id not in self._agents and agent_id in self.catalog:
            self.sync()
        return self._agents.get(agent_id)
