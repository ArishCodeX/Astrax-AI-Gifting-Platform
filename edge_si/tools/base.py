"""
Tool framework.

A Tool is a plain Python function plus a name, a one-line description and a
JSON-schema-like parameter spec. Agents show the LLM the list of their tools
and the LLM replies with {"tool": "<name>", "args": {...}}; the agent then
validates the args and calls the function. Every call is recorded as a
ToolCall so the trace (and the Treewinder ledger in Part 4) can see it.
"""
from __future__ import annotations

import contextvars

import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional


@dataclass
class Tool:
    name: str
    description: str
    parameters: Dict[str, Dict[str, Any]]  # {"arg": {"type": "number", "description": "...", "required": True}}
    fn: Callable[..., Dict[str, Any]]

    def prompt_line(self) -> str:
        args = ", ".join(
            f"{k}{'' if v.get('required') else '?'}: {v.get('type', 'any')}" for k, v in self.parameters.items()
        )
        return f"- {self.name}({args}): {self.description}"

    def clean_args(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Drop unknown args (LLM hallucinated parameters) and coerce simple types."""
        out: Dict[str, Any] = {}
        for k, spec in self.parameters.items():
            if k not in args or args[k] is None:
                continue
            v, t = args[k], spec.get("type")
            try:
                if t == "number":
                    v = float(v)
                elif t == "integer":
                    v = int(float(v))
                elif t == "boolean":
                    v = v if isinstance(v, bool) else str(v).lower() in {"true", "1", "yes"}
                elif t == "array" and not isinstance(v, list):
                    v = [v]
            except (TypeError, ValueError):
                continue
            out[k] = v
        return out

    def missing(self, args: Dict[str, Any]) -> List[str]:
        return [k for k, v in self.parameters.items() if v.get("required") and k not in args]


@dataclass
class ToolCall:
    tool: str
    args: Dict[str, Any]
    result: Dict[str, Any]
    latency_ms: float
    ok: bool = True
    error: Optional[str] = None


# AD Verse StateReconciler: while a run is being watched, every failed tool call is recorded here
TOOL_FAILURES: "contextvars.ContextVar[Optional[list]]" = contextvars.ContextVar("edge_si_tool_failures", default=None)


def _record_failure(call: "ToolCall") -> "ToolCall":
    sink = TOOL_FAILURES.get()
    if sink is not None and not call.ok:
        sink.append({"tool": call.tool, "error": call.error})
    return call


class ToolRegistry:
    def __init__(self, tools: Optional[List[Tool]] = None):
        self._tools: Dict[str, Tool] = {}
        for t in tools or []:
            self.register(t)

    def register(self, tool: Tool) -> None:
        self._tools[tool.name] = tool

    def get(self, name: str) -> Optional[Tool]:
        return self._tools.get(name)

    def names(self) -> List[str]:
        return list(self._tools)

    def prompt_block(self) -> str:
        return "\n".join(t.prompt_line() for t in self._tools.values())

    # Cyber Verse (SASE): when a mesh is attached, every call needs a signed internal token for this tool,
    # minted for the calling agent while it holds its own grant. No token, no call.
    mesh = None
    caller: Optional[str] = None

    def call(self, name: str, args: Dict[str, Any], token: Optional[str] = None) -> ToolCall:
        tool = self._tools.get(name)
        t0 = time.perf_counter()
        if tool is None:
            return ToolCall(name, args, {}, 0.0, False, f"unknown tool '{name}'")
        if self.mesh is not None:
            token = token or self.mesh.tool_token(self.caller, name)
            denied = self.mesh.authorize_tool(token, name, self.caller)
            if denied:
                return ToolCall(name, args, {}, 0.0, False, f"internal token rejected: {denied}")
        clean = tool.clean_args(args)
        missing = tool.missing(clean)
        if missing:
            return ToolCall(name, clean, {}, 0.0, False, f"missing required args: {missing}")
        try:
            result = tool.fn(**clean)
            return ToolCall(name, clean, result, round((time.perf_counter() - t0) * 1000, 2))
        except Exception as exc:  # a tool error must not crash the agent; CRAG will see ok=False
            return _record_failure(ToolCall(name, clean, {}, round((time.perf_counter() - t0) * 1000, 2), False, str(exc)))
