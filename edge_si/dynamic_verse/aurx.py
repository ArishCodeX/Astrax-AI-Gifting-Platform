"""
AurX - routing intelligence.

    IntentClassifier    two-tier zero-shot intent (embedding >= 0.75, else LLM JSON in 0.5-0.75), BEFORE the router
    SemanticRouterV2    a highly ambiguous first message gets a clarifying question instead of a guess
    FallbackRouter      an agent that fails 3 times in a row hands its traffic to a backup agent or Human SI
    TimeTravelerAgent   "actually, go back to the previous hamper" -> an earlier Journe 2.0 version restored
"""
from __future__ import annotations

import copy
import hashlib
import json
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

from ..ad_verse.base import ActionLog, ADAgent
from ..devops.agent import is_user_fault
from ..fusion import journe
from ..llm.base import LLMError, LLMMessage


# ============================================================ 1. IntentClassifier
AGENT_CATEGORY = {"gifting_agent": "pricing", "esg_agent": "esg", "shipping_agent": "logistics", "tax_agent": "tax",
                  "inventory_agent": "inventory", "vendor_agent": "vendor", "greeting_card_agent": "cards",
                  "compliance_agent": "compliance", "quotation_agent": "quotation", "csv_agent": "employees"}
# a request is split into task clauses at these boundaries ("build a hamper, calculate shipping and do the taxes")
_CLAUSE_RE = re.compile(r"\s*(?:,|;|\band then\b|\bthen\b|\band\b|\bplus\b|\balso\b|\bafter that\b)\s*", re.I)
_TASK_STARTERS = set("""build create make design curate assemble put plan calculate compute estimate work figure do
find check verify write draft add include prepare send ship deliver get give show list quote book arrange generate
issue source suggest recommend tell compare break run cost what how which who can could is are does will would should
need want""".split())
LLM_INTENT_PROMPT = (
    "You are the intent classifier of the Edge SI gifting system. Pick the ONE agent whose job matches the "
    "user's text.\nAvailable agents:\n{agents}\n- none: no agent fits.\n"
    'Reply with JSON only: {{"agent_id": "<id>", "confidence": <0..1>, "reasoning": "<few words>"}}')


@dataclass
class Intents:
    categories: List[str]
    agents: List[str]                   # in the order they are mentioned
    multi_task: bool
    spans: Dict[str, str] = field(default_factory=dict)
    primary: Optional[str] = None       # best agent for the whole request
    tier: str = "none"                  # embedding | llm | none  (how `primary` was decided)
    score: float = 0.0                  # zero-shot similarity of `primary`
    segments: List[Dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {"categories": self.categories, "agents": self.agents, "multi_task": self.multi_task,
                "primary": self.primary, "tier": self.tier, "score": round(self.score, 3), "segments": self.segments}


_AMOUNT_RE = re.compile(r"(?<!\w)(?:₹|\$|€|rs\.?\s*|inr\s*)?\d[\d,.]*\s*(?:rupees|rs\.?|inr|usd|dollars|%|k\b)?", re.I)


class IntentClassifier(ADAgent):
    """
    Two-tier zero-shot classifier, run BEFORE the Semantic Router.

      Tier 1  local embedder: each task clause is compared with every agent's description, example
              prompts and keyword labels (zero-shot: no training, the agent cards are the labels).
              similarity >= route_threshold (0.75) with a clear lead -> decided instantly, no LLM.
      Tier 2  llm_threshold (0.5) <= similarity < 0.75, or a near tie -> the LLM classifies the clause
              into strict JSON {agent_id, confidence}, shown the top candidates.
      below   no intent: the request goes to the Semantic Router / Organizer as before.

    Two or more clauses with different agents = a multi-task request (TaskPrioritizer builds a DAG).
    """
    name, group = "intent_classifier", "AurX"

    def __init__(self, log: ActionLog, catalog, embedder=None, llm_getter=None, route_threshold: float = 0.75,
                 llm_threshold: float = 0.5, tie_margin: float = 0.03, llm_min_confidence: float = 0.4,
                 log_each: bool = True, cache_size: int = 2000):
        super().__init__(log)
        self.catalog, self.embedder, self.llm_getter = catalog, embedder, llm_getter
        self.route_threshold, self.llm_threshold = route_threshold, llm_threshold
        self.tie_margin, self.llm_min_confidence, self.log_each = tie_margin, llm_min_confidence, log_each
        self._protos: Dict[str, Any] = {}
        self._proto_key = None
        self._llm_cache: Dict[str, Optional[Dict[str, Any]]] = {}
        self.cache_size = cache_size
        self._lock = threading.Lock()
        self.counts: Dict[str, int] = {}
        self.tiers = {"embedding": 0, "llm": 0, "none": 0}

    # ------------------------------------------------------------ tier 1
    @staticmethod
    def intent_text(text: str) -> str:
        """Numbers, amounts and currencies carry no intent ("200 hampers under 1000" = "hampers under"),
        and with a lexical embedder they only dilute the match, so tier 1 compares the text without them."""
        return re.sub(r"\s+", " ", _AMOUNT_RE.sub(" ", text)).strip() or text

    def _prototypes(self):
        key = tuple(p.id for p in self.catalog.all())
        if key != self._proto_key:
            protos = {}
            for p in self.catalog.all():
                texts = [self.intent_text(t) for t in (p.description, *p.examples, *p.keywords) if t]
                protos[p.id] = np.stack([self.embedder.embed(t) for t in texts if t])
            self._protos, self._proto_key = protos, key
        return self._protos

    def zero_shot(self, text: str) -> List[Tuple[str, float, float]]:
        """[(agent_id, max similarity, mean of its top-3)] best first."""
        v = self.embedder.embed(self.intent_text(text))
        out = []
        for aid, m in self._prototypes().items():
            sims = np.sort(m @ v)[::-1]
            out.append((aid, float(sims[0]), float(sims[:3].mean())))
        out.sort(key=lambda t: (t[1], t[2]), reverse=True)
        return out

    # ------------------------------------------------------------ tier 2
    def llm_classify(self, text: str, candidates: List[str]) -> Optional[Dict[str, Any]]:
        key = text.strip().lower() + "|" + ",".join(candidates)
        with self._lock:
            if key in self._llm_cache:
                return self._llm_cache[key]
        lines = []
        for aid in candidates:
            p = self.catalog.get(aid)
            if p:
                lines.append(f"- {aid}: {p.description} Keywords: {', '.join(p.keywords)}.")
        out = None
        llm = self.llm_getter() if self.llm_getter else None
        if llm is not None:
            try:
                resp = llm.chat([LLMMessage("system", LLM_INTENT_PROMPT.format(agents="\n".join(lines))),
                                 LLMMessage("user", text)], json_mode=True, temperature=0.0, max_tokens=80)
                data = resp.json()
                aid = str(data.get("agent_id", "")).strip()
                conf = float(data.get("confidence", 0) or 0)
                if aid in candidates and conf >= self.llm_min_confidence:
                    out = {"agent_id": aid, "confidence": round(conf, 2), "model": f"{resp.provider}:{resp.model}"}
            except (LLMError, ValueError, TypeError, AttributeError):
                out = None
        with self._lock:
            if len(self._llm_cache) >= self.cache_size:
                self._llm_cache.clear()
            self._llm_cache[key] = out
        return out

    def _segment(self, text: str, allow_llm: bool) -> Dict[str, Any]:
        ranked = self.zero_shot(text)
        top, second = ranked[0], ranked[1] if len(ranked) > 1 else (None, 0.0, 0.0)
        seg = {"text": text[:80], "best": top[0], "score": round(top[1], 3), "agent": None, "tier": "none"}
        clear_lead = top[1] - second[1] >= self.tie_margin or top[2] - second[2] >= self.tie_margin
        if top[1] >= self.route_threshold and clear_lead:
            seg.update(agent=top[0], tier="embedding")
        elif top[1] >= self.llm_threshold:
            seg["candidates"] = [a for a, sc, _ in ranked if sc >= self.llm_threshold - 0.1][:4] or [top[0]]
            seg["tier"] = "pending"
            if allow_llm:
                self._llm_segment(seg, text)
        return seg

    def _llm_segment(self, seg: Dict[str, Any], text: str) -> None:
        got = self.llm_classify(text, seg.pop("candidates", [seg["best"]]))
        if got:
            seg.update(agent=got["agent_id"], tier="llm", llm_confidence=got["confidence"])
        else:
            seg["tier"] = "none"

    @staticmethod
    def task_clauses(prompt: str) -> List[str]:
        """Split at conjunctions, but only where a new task starts: an action verb / question
        ("..., calculate shipping and build 300 hampers"), or "the/a ..." right after a verb clause
        ("calculate shipping and the taxes"). "P002, N003 and P013" stays one clause."""
        parts = [p for p in _CLAUSE_RE.split(prompt) if p and p.strip()]
        out: List[str] = []
        prev_verb = False
        for p in parts:
            words = re.sub(r"^(please|also|then|kindly)\s+", "", p.strip(), flags=re.I).split()
            first = words[0].lower() if words else ""
            is_verb = first in _TASK_STARTERS
            elliptic = first in ("the", "a", "an", "our", "my") and prev_verb and len(words) >= 2
            if out and not (is_verb or elliptic):
                out[-1] = f"{out[-1]}, {p.strip()}"
                continue
            out.append(p.strip())
            prev_verb = is_verb or (prev_verb and elliptic)
        return [c for c in out if len(c.split()) >= 2] or [prompt]

    def classify(self, prompt: str, request_id: str = "-") -> Intents:
        if self.embedder is None:
            return Intents([], [], False)
        clauses = self.task_clauses(prompt)
        multi = len(clauses) > 1   # several task clauses: the LLM tier is needed now to know the agents
        segs = [self._segment(c, allow_llm=multi) for c in clauses]
        it = self._assemble(segs)
        if self.log_each and (it.agents or it.tier == "pending"):
            self._log(it, request_id)
        return it

    def _assemble(self, segs: List[Dict[str, Any]]) -> Intents:
        agents, spans = [], {}
        for sg in segs:
            if sg["agent"] and sg["agent"] not in agents:
                agents.append(sg["agent"])
                spans[sg["agent"]] = sg["text"]
        primary, tier, score = None, "none", 0.0
        if len(segs) == 1:
            sg = segs[0]
            primary, tier, score = sg["agent"], sg["tier"], sg["score"]
        elif agents:
            best = max((sg for sg in segs if sg["agent"]), key=lambda x: x["score"])
            primary, tier, score = best["agent"], best["tier"], best["score"]
        cats = [AGENT_CATEGORY.get(a, a) for a in agents]
        it = Intents(cats, agents, len(agents) >= 2, spans, primary, tier, score, segs)
        with self._lock:
            self.tiers[it.tier] = self.tiers.get(it.tier, 0) + 1
            for c in cats:
                self.counts[c] = self.counts.get(c, 0) + 1
        return it

    def resolve(self, it: Intents, request_id: str = "-") -> Intents:
        """Tier 2 on demand: the single clause was ambiguous (0.5-0.75) and the router is not confident either,
        so the LLM classifies it now (no LLM call is spent when the router already knows the answer)."""
        if it.tier != "pending" or not it.segments:
            return it
        seg = it.segments[0]
        self._llm_segment(seg, seg["text"])
        out = self._assemble(it.segments)
        if self.log_each:
            self._log(out, request_id)
        return out

    def _log(self, it: Intents, request_id: str) -> None:
        tiers = "/".join(sorted({sg["tier"] for sg in it.segments if sg["tier"] != "none"})) or "none"
        self.act("classified", f"Intent: {', '.join(it.categories) or 'ambiguous'}"
                 f"{' (multi-task)' if it.multi_task else ''} via {tiers}", "INTENT", request_id=request_id,
                 **it.to_dict())

    def status(self) -> Dict[str, Any]:
        return {**super().status(), "by_category": dict(self.counts), "by_tier": dict(self.tiers),
                "route_threshold": self.route_threshold, "llm_threshold": self.llm_threshold,
                "embedder": getattr(self.embedder, "name", None)}


# ============================================================ 2. SemanticRouterV2
class SemanticRouterV2(ADAgent):
    """
    The router's top two agents are nearly tied, neither is confident, the intent model found nothing,
    and there is no conversation to lean on: ask which one the user means.
    """
    name, group = "semantic_router_v2", "AurX"

    def __init__(self, log: ActionLog, catalog, margin: float = 0.03, max_confidence: float = 0.35):
        super().__init__(log)
        self.catalog, self.margin, self.max_confidence = catalog, margin, max_confidence
        self.asked = 0

    def clarify(self, prompt, route, decision, intents, history, request_id="-", session_id="-") -> Optional[str]:
        if decision.agent_id == "none" or decision.path in ("fast_path", "session_continuation"):
            return None
        if history or (intents is not None and intents.agents) or route.source == "kv_cache":
            return None
        c = route.candidates or []
        if len(c) < 2 or c[0].total >= self.max_confidence or c[0].total - c[1].total >= self.margin:
            return None
        a, b = self.catalog.get(c[0].agent_id), self.catalog.get(c[1].agent_id)
        if not a or not b:
            return None
        q = (f"I want to get this right. Do you want help with {a.name.lower()} ({a.description.split('.')[0].lower()}), "
             f"or with {b.name.lower()} ({b.description.split('.')[0].lower()})?")
        self.asked += 1
        self.act("clarifying_question", f"Ambiguous request: {c[0].agent_id} {c[0].total:.2f} vs {c[1].agent_id} "
                 f"{c[1].total:.2f}; asked the user instead of guessing", "CLARIFY", request_id=request_id,
                 session_id=session_id, candidates=[c[0].agent_id, c[1].agent_id],
                 scores=[round(c[0].total, 3), round(c[1].total, 3)])
        return q

    def status(self) -> Dict[str, Any]:
        return {**super().status(), "clarifying_questions": self.asked, "tie_margin": self.margin,
                "max_confidence": self.max_confidence}


# ============================================================== 3. FallbackRouter
BACKUPS = {"quotation_agent": "gifting_agent", "inventory_agent": "vendor_agent", "vendor_agent": "inventory_agent"}


class FallbackRouter(ADAgent):
    """
    Counts agent-caused failures in a row (a user asking for the impossible doesn't count). At
    `threshold` the agent is tripped: its requests go to its backup agent, or to Human SI. Every
    `probe_after_s` one request is let through to test it; a success closes the breaker.
    """
    name, group = "fallback_router", "AurX"

    def __init__(self, log: ActionLog, threshold: int = 3, probe_after_s: float = 60.0, backups=None):
        super().__init__(log)
        self.threshold, self.probe_after_s = threshold, probe_after_s
        self.backups = dict(BACKUPS if backups is None else backups)
        self.streak: Dict[str, int] = {}
        self.tripped: Dict[str, float] = {}
        self._lock = threading.Lock()
        self.redirects = 0

    @staticmethod
    def is_agent_failure(result) -> bool:
        if result is None:
            return True
        data = result.data or {}
        if data.get("needs") or "crag_passed" not in data or data["crag_passed"]:
            return False
        reasons = [r for t in result.trace if t.get("verdict") == "FAIL" for r in t.get("reasons", [])]
        return not reasons or not all(is_user_fault(r) for r in reasons)

    def record(self, agent_id: str, failed: bool, result=None, reason: str = "") -> Optional[Dict[str, Any]]:
        with self._lock:
            if failed:
                n = self.streak[agent_id] = self.streak.get(agent_id, 0) + 1
                if n == self.threshold:
                    self.tripped[agent_id] = time.time()
                    trip = True
                else:
                    trip = False
            else:
                was = agent_id in self.tripped
                self.streak[agent_id] = 0
                self.tripped.pop(agent_id, None)
                trip = None if not was else False
        if failed and trip:
            return self.act("agent_tripped", f"{agent_id} failed {self.threshold} times in a row; its requests now go "
                            f"to {self.backups.get(agent_id, 'Human SI')}", "TRIP", target_agent=agent_id,
                            reason=reason or "agent-caused CRAG failures")
        if not failed and trip is False:
            return self.act("agent_restored", f"{agent_id} answered correctly again; normal routing restored",
                            "RESTORE", target_agent=agent_id)
        return None

    def redirect(self, agent_id: str, request_id: str = "-", session_id: str = "-") -> Optional[Dict[str, Any]]:
        with self._lock:
            at = self.tripped.get(agent_id)
            if at is None:
                return None
            if time.time() - at >= self.probe_after_s:
                self.tripped[agent_id] = time.time()        # one probe per window
                probe = True
            else:
                probe = False
            backup = self.backups.get(agent_id)
            backup_ok = backup is not None and backup not in self.tripped
        if probe:
            self.act("probe", f"Letting one request through to test {agent_id}", "PROBE", request_id=request_id,
                     session_id=session_id, target_agent=agent_id)
            return None
        to = backup if backup_ok else "human_si"
        reason = f"{agent_id} failed {self.streak.get(agent_id, 0)} times in a row"
        self.redirects += 1
        self.act("rerouted", f"{reason}; routed to {to.replace('_', ' ')}", "REROUTE", request_id=request_id,
                 session_id=session_id, target_agent=agent_id, to=to)
        return {"from": agent_id, "to": to, "reason": reason}

    def reset(self, agent_id: str) -> bool:
        with self._lock:
            had = agent_id in self.tripped or self.streak.get(agent_id)
            self.streak.pop(agent_id, None)
            self.tripped.pop(agent_id, None)
        return bool(had)

    def status(self) -> Dict[str, Any]:
        return {**super().status(), "threshold": self.threshold, "streaks": {a: n for a, n in self.streak.items() if n},
                "tripped": sorted(self.tripped), "backups": self.backups, "redirects": self.redirects}


# =========================================================== 4. TimeTravelerAgent
_TRAVEL_RE = re.compile(
    r"\b(go(ing)? back|revert|undo|restore|roll ?back|switch back|bring back|return)\b[^.?!]{0,50}"
    r"\b(previous|prior|last|earlier|old|older|original|first|before)\b"
    r"|\bundo (that|this|the last change|it)\b|\b(go|step) back (\d+|one|two|three) (steps?|versions?)\b", re.I)
_WORD_NUM = {"one": 1, "two": 2, "three": 3}


def _fingerprint(state: Dict[str, Any]) -> str:
    facts = (state.get("journe") or {}).get("facts", {})
    body = {k: f.get("value") for k, f in sorted(facts.items())}
    return hashlib.sha1(json.dumps(body, sort_keys=True, default=str).encode()).hexdigest()[:12]


def _hamper_sig(state: Dict[str, Any]) -> Optional[str]:
    h = journe.recall(state, "hamper")
    if not h:
        return None
    return hashlib.sha1(json.dumps(h, sort_keys=True, default=str).encode()).hexdigest()[:12]


class TimeTravelerAgent(ADAgent):
    """A version of the conversation's Journe 2.0 after every turn that changed it; restore by asking.

    P1 Phase 1: with a database-backed SessionMemory (the engine always passes one), a version is a row in
    journe_versions plus its journe_facts rows - nothing is deep-copied into RAM. Going back is one query
    for that version's facts (SessionStore.load(travel_number=N)). Without a memory (unit use) it falls back
    to the old in-RAM list of deep copies."""
    name, group = "time_traveler", "AurX"

    def __init__(self, log: ActionLog, max_versions: int = 20, memory=None):
        super().__init__(log)
        self.max_versions = max_versions
        self.memory = memory if getattr(memory, "store", None) is not None else None
        self._ram: Dict[str, List[Dict[str, Any]]] = {}       # fallback only (no database)
        self._lock = threading.Lock()

    @property
    def versions(self) -> Dict[str, List[Dict[str, Any]]]:
        """{session_id: [version metadata, ...]} - from the database (no state bodies)."""
        if self.memory is not None:
            return self.memory.store.travel_index()
        with self._lock:
            return {sid: [{k: v for k, v in x.items() if k != "state"} for x in vs] for sid, vs in self._ram.items()}

    def _list(self, session_id: str) -> List[Dict[str, Any]]:
        if self.memory is not None:
            return self.memory.store.travel_versions(session_id)
        with self._lock:
            return list(self._ram.get(session_id, []))

    def snapshot(self, session_id: str, state: Dict[str, Any], request_id: str = "-") -> Optional[Dict[str, Any]]:
        fp = _fingerprint(state)
        if self.memory is not None:
            if not (state.get("journe") or {}).get("facts"):
                return None
            if self.memory.store.last_travel_fingerprint(session_id) == fp:
                return None
            v = self.memory.save_version(session_id, state, request_id, travel=True, fingerprint=fp,
                                         hamper_sig=_hamper_sig(state), keys=journe.keys(state),
                                         max_travel=self.max_versions)
            return {**v, "version": v["travel_number"]}
        with self._lock:
            vs = self._ram.setdefault(session_id, [])
            if (vs and vs[-1]["fingerprint"] == fp) or not (state.get("journe") or {}).get("facts"):
                return None
            v = {"version": (vs[-1]["version"] + 1) if vs else 1, "request_id": request_id, "ts": time.time(),
                 "fingerprint": fp, "hamper": _hamper_sig(state), "keys": journe.keys(state),
                 "state": copy.deepcopy(state)}
            vs.append(v)
            del vs[:-self.max_versions]
            return v

    def forget(self, session_id: str) -> None:
        """SessionMemory eviction hook. With the database, SessionMemory already deleted the versions in the
        same transaction as the rest of the conversation; the RAM fallback frees its deep copies here."""
        with self._lock:
            self._ram.pop(session_id, None)

    @staticmethod
    def wants_travel(prompt: str) -> bool:
        return bool(_TRAVEL_RE.search(prompt))

    def _pick(self, prompt: str, vs: List[Dict[str, Any]], state: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        cur_fp, cur_h = _fingerprint(state), _hamper_sig(state)
        older = [v for v in vs if v["fingerprint"] != cur_fp]
        if not older:
            return None
        if re.search(r"\b(original|first|very first)\b", prompt, re.I):
            with_h = [v for v in vs if v["hamper"]]
            return with_h[0] if with_h and with_h[0]["fingerprint"] != cur_fp else None
        m = re.search(r"\b(\d+|one|two|three) (steps?|versions?|hampers?) back\b|\bback (\d+|one|two|three) "
                      r"(steps?|versions?)\b", prompt, re.I)
        if m:
            n = m.group(1) or m.group(3)
            n = int(_WORD_NUM.get(n.lower(), n))
            idx = next((i for i in range(len(vs) - 1, -1, -1) if vs[i]["fingerprint"] == cur_fp), len(vs))
            j = idx - n
            return vs[j] if 0 <= j < len(vs) else None
        if re.search(r"\bhampers?\b", prompt, re.I):
            for v in reversed(vs):
                if v["hamper"] and v["hamper"] != cur_h:
                    return v
            return None
        return older[-1]

    @staticmethod
    def _describe(state: Dict[str, Any]) -> str:
        h = journe.recall(state, "hamper") or {}
        if not h.get("selected"):
            return f"Restored memory keys: {', '.join(journe.keys(state)) or 'none'}."
        items = ", ".join(it.get("name", it.get("id", "?")) for it in h["selected"])
        line = f"{len(h['selected'])} items ({items}), ₹{h.get('total_price', 0):,.0f} per hamper"
        if h.get("quantity"):
            line += f" for {h['quantity']} hampers"
        extra = [k for k in journe.keys(state) if k != "hamper"]
        return line + (f". Also restored with it: {', '.join(extra)}." if extra else ".")

    def handle(self, prompt: str, session_id: str, state: Dict[str, Any], request_id: str = "-") -> Optional[Dict[str, Any]]:
        if not self.wants_travel(prompt):
            return None
        vs = self._list(session_id)
        target = self._pick(prompt, vs, state)
        if target is None:
            self.act("nothing_to_restore", f"Session {session_id} asked to go back, but there is no earlier version",
                     "NOOP", request_id=request_id, session_id=session_id, versions=len(vs))
            return {"restored": False, "versions": len(vs),
                    "answer": "There's no earlier version of this conversation to go back to yet."}
        before = journe.keys(state)
        if self.memory is not None:   # one query for that version's facts, straight from the database
            restored = self.memory.store.load(session_id, travel_number=target["version"]) or {}
        else:
            restored = copy.deepcopy(target["state"])
        state.clear()
        state.update(restored)
        desc = self._describe(state)
        e = self.act("time_travel", f"Restored session {session_id} to version {target['version']} "
                     f"(from request {target['request_id']})", "RESTORE", request_id=request_id, session_id=session_id,
                     version=target["version"], from_request=target["request_id"], keys_before=before,
                     keys_after=journe.keys(state))
        when = time.strftime("%H:%M", time.localtime(target["ts"]))
        return {"restored": True, "version": target["version"], "from_request": target["request_id"],
                "ledger_block": e["ledger_block"],
                "answer": f"Done. I went back to the earlier version from {when} (version {target['version']}): {desc}"}

    def history(self, session_id: str) -> List[Dict[str, Any]]:
        return [{k: v for k, v in x.items() if k != "state"} for x in self._list(session_id)]

    def status(self) -> Dict[str, Any]:
        return {**super().status(), "sessions": len(self.versions), "max_versions": self.max_versions,
                "storage": self.memory.backend() if self.memory is not None else "ram"}
