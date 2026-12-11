"""
The 30 agents of the Pyramid Verse, in one table: which verse, which sub-group, what each does,
and how it runs (inline on the request path, in a background loop, or on events).

    Cyber Triangle Verse (base)    10 security agents        ZTA | SASE | CSMA
    AD Verse (left)                10 infrastructure agents  Claritus 2.0 | Mini Zenith | Flourish
    Dynamic Routing Verse (right)  10 intelligence agents    AurX | MemX | CerX
    Human SI (apex)                the CEO override queue every verse escalates to

Both the /v1/apex/status endpoint and the Mermaid diagram are built from this table, so the dashboard and
the diagram can never drift from the code.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List


@dataclass(frozen=True)
class AgentSpec:
    id: str
    verse: str          # cyber | ad | dynamic
    group: str          # ZTA / SASE / CSMA, Claritus 2.0 / Mini Zenith / Flourish, AurX / MemX / CerX
    title: str
    role: str
    mode: str           # inline (request path) | background (own loop) | event (called on an event)


VERSES: Dict[str, Dict[str, str]] = {
    "cyber": {"name": "Cyber Triangle Verse", "position": "base", "focus": "security",
              "ledger_kind": "security_verse"},
    "ad": {"name": "AD Verse", "position": "left", "focus": "infrastructure", "ledger_kind": "ad_verse"},
    "dynamic": {"name": "Dynamic Routing Verse", "position": "right", "focus": "routing, memory and execution",
                "ledger_kind": "dynamic_verse"},
}

GROUPS: Dict[str, List[str]] = {
    "cyber": ["ZTA", "SASE", "CSMA"],
    "ad": ["Claritus 2.0", "Mini Zenith", "Flourish"],
    "dynamic": ["AurX", "MemX", "CerX"],
}

AGENTS: List[AgentSpec] = [
    # ---------------------------------------------------------------- Cyber Triangle Verse (base)
    AgentSpec("auth", "cyber", "ZTA", "Auth", "verifies every caller's identity and role against the path policy", "inline"),
    AgentSpec("pii_redactor", "cyber", "ZTA", "PII Redactor", "removes personal data from prompts before any agent sees them", "inline"),
    AgentSpec("dlp", "cyber", "ZTA", "DLP", "scrubs secrets, hashes and leaked system prompts from every answer", "inline"),
    AgentSpec("token_issuer", "cyber", "SASE", "Token Issuer", "signs short-lived grants for every internal agent and tool call", "inline"),
    AgentSpec("rate_limit_arbiter", "cyber", "SASE", "Rate Limit Arbiter", "trust score 0-100 sets each user's rate limit", "inline"),
    AgentSpec("firewall", "cyber", "SASE", "Firewall", "strikes and time-boxed blocks for users and IPs", "inline"),
    AgentSpec("anomaly_detector", "cyber", "CSMA", "Anomaly Detector", "flags and cools down abnormal request bursts", "inline"),
    AgentSpec("threat_intel", "cyber", "CSMA", "Threat Intel", "matches prompts against a signature feed of known attacks", "inline"),
    AgentSpec("sandbox_guardian", "cyber", "CSMA", "Sandbox Guardian", "watches the tool sandbox workers and kills runaways", "background"),
    AgentSpec("audit", "cyber", "CSMA", "Audit", "writes every security decision to the ledger", "inline"),
    # ---------------------------------------------------------------- AD Verse (left)
    AgentSpec("claritus_core", "ad", "Claritus 2.0", "Claritus Core", "live state and health of every verse", "background"),
    AgentSpec("memory_allocator", "ad", "Claritus 2.0", "Memory Allocator", "caps each conversation's Journe 2.0 at 50 keys", "background"),
    AgentSpec("state_reconciler", "ad", "Claritus 2.0", "State Reconciler", "checkpoints Journe before each agent and rolls back a crash", "event"),
    AgentSpec("rollback_agent", "ad", "Claritus 2.0", "Rollback Agent", "rolls back bad deployments and hardens locked-out agents", "event"),
    AgentSpec("mini_zenith", "ad", "Mini Zenith", "Mini Zenith", "agent-level scaling: a queued agent gets isolated duplicates", "background"),
    AgentSpec("cpuv_governor", "ad", "Mini Zenith", "CPU-V Governor", "throttles LLM work above 85% CPU", "background"),
    AgentSpec("cache_optimizer", "ad", "Mini Zenith", "Cache Optimizer", "prunes stale and never-hit cache entries", "background"),
    AgentSpec("db_sharder", "ad", "Mini Zenith", "DB Sharder", "splits the product catalog into category shards", "event"),
    AgentSpec("flourish", "ad", "Flourish", "Flourish", "restarts dead services and replaces hung sub-organizers", "background"),
    AgentSpec("replica_manager", "ad", "Flourish", "Replica Manager", "removes server replicas that stop sending heartbeats", "background"),
    # ---------------------------------------------------------------- Dynamic Routing Verse (right)
    AgentSpec("intent_classifier", "dynamic", "AurX", "Intent Classifier", "two-tier zero-shot intent: embedding, then LLM JSON", "inline"),
    AgentSpec("semantic_router_v2", "dynamic", "AurX", "Semantic Router V2", "asks a clarifying question instead of guessing", "inline"),
    AgentSpec("fallback_router", "dynamic", "AurX", "Fallback Router", "a failing agent hands over to its backup or to Human SI", "inline"),
    AgentSpec("time_traveler", "dynamic", "AurX", "Time Traveler", "restores an earlier Journe 2.0 version on request", "inline"),
    AgentSpec("context_compressor", "dynamic", "MemX", "Context Compressor", "2-sentence abstractive summary of old history", "inline"),
    AgentSpec("state_syncer", "dynamic", "MemX", "State Syncer", "binds agent duplicates to the same Journe state", "event"),
    AgentSpec("hallucination_checker", "dynamic", "CerX", "Hallucination Checker", "NLI + maths check of every claim before global CRAG", "inline"),
    AgentSpec("task_prioritizer", "dynamic", "CerX", "Task Prioritizer", "multi-task DAG; independent nodes run in parallel", "inline"),
    AgentSpec("cross_agent_communicator", "dynamic", "CerX", "Cross-Agent Communicator", "lets one agent ask another directly", "inline"),
    AgentSpec("result_synthesizer", "dynamic", "CerX", "Result Synthesizer", "merges DAG answers into one response", "inline"),
]

BY_ID: Dict[str, AgentSpec] = {a.id: a for a in AGENTS}


def agents_of(verse: str) -> List[AgentSpec]:
    return [a for a in AGENTS if a.verse == verse]
