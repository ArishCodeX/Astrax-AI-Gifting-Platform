"""
ToolAgent: an LLMAgent that lets the LLM decide which tool to call.

The agent shows the LLM its tools and asks for {"tool": ..., "args": {...}}.
Anything the LLM leaves out is filled by deterministic parsing; anything it
invents (unknown tool, unknown args) is dropped. Subclasses (GiftingAgent,
ESGAgent) wrap the tool call in their own CRAG loop.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from ..llm.base import LLMClient, LLMError, LLMMessage
from ..llm.token_minimizer import TokenMinimizer
from ..tools.base import ToolRegistry
from .base import LLMAgent
from .catalog import AgentProfile

TOOL_CALL_MARKER = "Reply with a tool call"


class ToolAgent(LLMAgent):
    tools: ToolRegistry

    def __init__(self, profile: AgentProfile, llm: LLMClient, minimizer: TokenMinimizer, **deps: Any):
        super().__init__(profile, llm, minimizer)
        self.deps = deps
        self.tools = self.build_tools()
        self.usage = {"prompt_tokens": 0, "completion_tokens": 0, "llm_calls": 0, "used_fallback": False}

    def build_tools(self) -> ToolRegistry:
        """Subclasses return their tools. Called per run, so tool functions bind to the run's own copy."""
        return ToolRegistry()

    # ------------------------------------------------------------ LLM calls
    def _llm(self, messages: List[LLMMessage], **kw: Any):
        resp = self.llm.chat(messages, **kw)
        self.usage["prompt_tokens"] += resp.prompt_tokens
        self.usage["completion_tokens"] += resp.completion_tokens
        self.usage["llm_calls"] += 1
        self.usage["used_fallback"] |= "fallback_reason" in resp.raw
        return resp

    def tool_system_prompt(self, extra: str = "") -> str:
        return (
            f"{self.system_prompt()}\n\nYou can call these tools:\n{self.tools.prompt_block()}\n"
            "- none(): no tool fits; ask the user for what is missing.\n"
            f"{extra}"
            f'{TOOL_CALL_MARKER} as JSON only: {{"tool": "<name>", "args": {{...}}}}. '
            "Only use argument names listed above. Do not invent product ids."
        )

    def choose_tool(self, task: str, history: Optional[List[LLMMessage]], extra: str = "") -> Tuple[str, Dict[str, Any]]:
        ctx = self.minimizer.compress(self.tool_system_prompt(extra), history or [], task)
        self.last_context_stats = ctx.stats()
        try:
            data = self._llm(ctx.messages, json_mode=True, temperature=0.0, max_tokens=250).json()
        except LLMError:
            data = {}
        tool = str(data.get("tool", "")).strip()
        args = data.get("args") if isinstance(data.get("args"), dict) else {}
        if tool not in self.tools.names():
            tool = self.default_tool(task) or "none"
            args = {}
        return tool, args

    def default_tool(self, task: str) -> Optional[str]:
        names = self.tools.names()
        return names[0] if names else None

    def reset_usage(self) -> None:
        self.usage = {"prompt_tokens": 0, "completion_tokens": 0, "llm_calls": 0, "used_fallback": False}
        self.last_context_stats: Dict[str, Any] = {}

    # Agents are shared between requests; each run works on its own shallow copy so token
    # counters and per-run state never leak between concurrent users.
    def run(self, task: str, history: Optional[List[LLMMessage]] = None, state: Optional[Dict[str, Any]] = None):
        import copy

        refused = self.denied()
        if refused:
            return refused
        if self.controls is not None and self.controls.tools_disabled(self.id):
            # Part 7: DevOps locked this agent's tools after repeated failures -> safe answer + human review
            until = self.controls.tools_disabled_until(self.id) or 0
            from .base import AgentResult

            return AgentResult(
                agent_id=self.id, provider="devops", model="-", output=(
                    f"{self.profile.name} is temporarily in maintenance after repeated failures "
                    f"(about {max(1, int((until - __import__('time').time()) // 60))} min). "
                    "A person from our team will take over this request."),
                data={"tools_disabled": True, "needs_human": True, "context_free": False})
        runner = copy.copy(self)
        runner.reset_usage()
        runner.tools = runner.build_tools()
        runner.tools.mesh, runner.tools.caller = self.mesh, self.id   # tool calls need internal tokens
        return runner._run(task, history or [], state if state is not None else {})

    def _run(self, task: str, history: List[LLMMessage], state: Dict[str, Any]):  # pragma: no cover
        raise NotImplementedError
