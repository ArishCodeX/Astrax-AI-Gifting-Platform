"""Part 2 tests: model layer providers, fallback, token minimizer, Organizer LLM, /v1/chat."""
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from edge_si.config import EdgeSIConfig
from edge_si.core.embedder import HashingEmbedder
from edge_si.engine import EdgeSIEngine
from edge_si.llm.base import LLMClient, LLMError, LLMMessage, LLMResponse, extract_json
from edge_si.llm.factory import ResilientLLM, build_llm
from edge_si.llm.providers import GeminiClient, MockLLM, OllamaClient, OpenAIClient
from edge_si.llm.token_minimizer import TokenMinimizer, messages_tokens

MSGS = [LLMMessage("system", "be brief"), LLMMessage("user", "hi")]


# ------------------------------------------------------------ providers
def _capture(response_json, store):
    def handler(request: httpx.Request):
        store["url"] = str(request.url)
        store["headers"] = dict(request.headers)
        store["body"] = json.loads(request.content)
        return httpx.Response(200, json=response_json)
    return httpx.MockTransport(handler)


def test_ollama_request_and_parse():
    s = {}
    t = _capture({"model": "llama3", "message": {"role": "assistant", "content": "{\"a\":1}"},
                  "prompt_eval_count": 12, "eval_count": 5}, s)
    r = OllamaClient("llama3", transport=t).chat(MSGS, json_mode=True)
    assert s["url"].endswith("/api/chat")
    assert s["body"]["stream"] is False and s["body"]["format"] == "json"
    assert s["body"]["messages"][0] == {"role": "system", "content": "be brief"}
    assert r.json() == {"a": 1} and r.prompt_tokens == 12 and r.completion_tokens == 5


def test_openai_request_and_parse():
    s = {}
    t = _capture({"model": "gpt-4o", "choices": [{"message": {"content": "hello"}}],
                  "usage": {"prompt_tokens": 7, "completion_tokens": 2}}, s)
    r = OpenAIClient("gpt-4o", api_key="sk-test", transport=t).chat(MSGS, json_mode=True)
    assert s["url"].endswith("/chat/completions")
    assert s["headers"]["authorization"] == "Bearer sk-test"
    assert s["body"]["response_format"] == {"type": "json_object"}
    assert r.text == "hello" and r.total_tokens == 9


def test_gemini_request_and_parse():
    s = {}
    t = _capture({"candidates": [{"content": {"parts": [{"text": "hey"}]}}],
                  "usageMetadata": {"promptTokenCount": 4, "candidatesTokenCount": 1}}, s)
    r = GeminiClient("gemini-3.8-flash", api_key="g-test", transport=t).chat(MSGS, json_mode=True)
    assert ":generateContent" in s["url"] and s["headers"]["x-goog-api-key"] == "g-test"
    assert s["body"]["systemInstruction"]["parts"][0]["text"] == "be brief"
    assert s["body"]["contents"] == [{"role": "user", "parts": [{"text": "hi"}]}]
    assert s["body"]["generationConfig"]["responseMimeType"] == "application/json"
    assert r.text == "hey" and r.total_tokens == 5


def test_missing_api_key_falls_back_to_mock(monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    cfg = EdgeSIConfig()
    cfg.llm_provider = "openai"
    assert build_llm(cfg).provider == "mock"


def test_ollama_down_falls_back_to_mock():
    def boom(request):
        raise httpx.ConnectError("refused")
    llm = ResilientLLM(OllamaClient("llama3", transport=httpx.MockTransport(boom)), MockLLM())
    r = llm.chat(MSGS)
    assert r.provider == "mock" and "fallback_reason" in r.raw and llm.stats["fallbacks"] == 1


def test_extract_json_tolerates_fences_and_chatter():
    assert extract_json('Sure!\n```json\n{"agent_id": "esg_agent"}\n```') == {"agent_id": "esg_agent"}
    assert extract_json('ok {"x": 2} done') == {"x": 2}
    with pytest.raises(LLMError):
        extract_json("no json here")


# ------------------------------------------------------- token minimizer
def test_token_minimizer_drops_irrelevant_history_and_keeps_recent():
    tm = TokenMinimizer(HashingEmbedder(512), budget=400, keep_last_turns=1, relevance_threshold=0.12)
    history = [
        LLMMessage("user", "What is the weather in Mumbai today?"),
        LLMMessage("assistant", "I cannot check weather. " * 30),
        LLMMessage("user", "Build 200 eco hampers with bamboo bottles under 1500 rupees"),
        LLMMessage("assistant", "Here is a hamper with a bamboo bottle, jute bag and seed pencils."),
        LLMMessage("user", "Tell me a joke about cricket"),
        LLMMessage("assistant", "Why did the cricket team bring string? To tie the match."),
        LLMMessage("user", "Tell me a joke about cricket"),  # duplicate
    ]
    res = tm.compress("system prompt", history, "Swap the bamboo bottle in the hamper for a steel one")
    texts = [m.content for m in res.messages]
    assert texts[0] == "system prompt" and texts[-1].startswith("Swap the bamboo")
    assert any("bamboo bottles under 1500" in t for t in texts)  # relevant older turn kept
    assert not any("weather" in t for t in texts)                # irrelevant turn dropped
    assert res.compressed_tokens < res.original_tokens and res.saved_pct > 30
    assert messages_tokens(res.messages) <= 400


def test_token_minimizer_respects_tiny_budget():
    tm = TokenMinimizer(HashingEmbedder(128), budget=40, keep_last_turns=3)
    history = [LLMMessage("user", "long message " * 50), LLMMessage("assistant", "reply " * 50)]
    res = tm.compress(None, history, "final question")
    assert res.messages[-1].content == "final question" and res.compressed_tokens <= 40


# --------------------------------------------------------------- organizer
class ScriptedLLM(LLMClient):
    provider = "scripted"

    def __init__(self, organizer_reply: str):
        super().__init__("scripted")
        self.organizer_reply = organizer_reply
        self.json_calls = 0

    def chat(self, messages, *, json_mode=False, temperature=None, max_tokens=None):
        if json_mode and "Organizer LLM" in messages[0].content:
            self.json_calls += 1
            return LLMResponse(self.organizer_reply, "scripted", "scripted", 50, 20)
        return LLMResponse("agent answer", "scripted", "scripted", 30, 10)


def _engine(tmp_path, llm=None):
    cfg = EdgeSIConfig()
    cfg.data_dir = tmp_path
    cfg.llm_provider = "mock"
    return EdgeSIEngine(cfg, llm=llm)


def test_fast_path_skips_organizer_llm(tmp_path):
    llm = ScriptedLLM('{"agent_id": "esg_agent"}')
    eng = _engine(tmp_path, llm)
    out = eng.organizer.handle("Build a Diwali gift hamper under 2000 rupees for 300 employees")
    assert out.decision["path"] == "fast_path" and llm.json_calls == 0
    assert out.result["agent_id"] == "gifting_agent" and "Optimal eco hamper" in out.answer


def test_low_confidence_goes_to_organizer_and_writes_back_to_cache(tmp_path):
    llm = ScriptedLLM('{"agent_id": "quotation_agent", "task": "Quote 50 units", "reasoning": "pricing", '
                      '"confidence": 0.8, "plan": ["price", "tax"]}')
    eng = _engine(tmp_path, llm)
    eng.cfg.organizer_fast_path_confidence = 0.99  # force the Organizer LLM
    first = eng.organizer.handle("how much for fifty of those")
    assert first.decision["path"] == "organizer_llm" and first.result["agent_id"] == "quotation_agent"
    assert llm.json_calls == 1
    # the Organizer's decision was written into the cached layer -> repeat is a cache hit, no LLM call
    second = eng.organizer.handle("how much for fifty of those")
    assert second.route["source"] == "kv_cache" and second.route["agent_id"] == "quotation_agent"
    assert second.decision["path"] == "fast_path" and llm.json_calls == 1


def test_hallucinated_agent_falls_back_to_router(tmp_path):
    eng = _engine(tmp_path, ScriptedLLM('{"agent_id": "pizza_agent"}'))
    eng.cfg.organizer_fast_path_confidence = 0.99
    out = eng.organizer.handle("Generate an ESG impact certificate for order 1042")
    assert out.decision["path"] == "organizer_fallback" and out.result["agent_id"] == "esg_agent"


def test_garbage_json_and_none_agent(tmp_path):
    eng = _engine(tmp_path, ScriptedLLM("I think maybe the ESG one?"))
    out = eng.organizer.handle("zzqx blorf wibble")
    assert out.decision["path"] == "clarify" and out.result is None and "tell me" in out.answer.lower()


def test_session_memory_and_mock_end_to_end(tmp_path):
    eng = _engine(tmp_path)  # real MockLLM
    a = eng.organizer.handle("I need 500 eco-friendly welcome kits for $50 each", session_id="s1")
    b = eng.organizer.handle("How much CO2 will that save?", session_id="s1")
    assert a.result["agent_id"] == "gifting_agent" and b.result["agent_id"] == "esg_agent"
    assert len(eng.memory.history("s1")) == 4
    assert [t["step"] for t in b.trace if t["step"] != "agent_lock"][:4] == ["antibot", "router", "organizer", "agent"]


def test_chat_api(tmp_path, monkeypatch):
    from edge_si import engine as engine_mod
    from edge_si.api.server import app

    monkeypatch.setattr(engine_mod, "_engine", _engine(tmp_path))
    c = TestClient(app)
    r = c.post("/v1/chat", json={"prompt": "Send me a quotation for 200 hampers with GST", "session_id": "demo"}).json()
    assert r["result"]["agent_id"] == "quotation_agent" and r["tokens"]["total"] > 0
    assert c.get("/v1/llm/status").json()["provider"] == "mock"
    assert len(c.get("/v1/sessions/demo").json()) == 2
    assert c.delete("/v1/sessions/demo").status_code == 200


def test_follow_up_stays_with_previous_agent(tmp_path):
    eng = _engine(tmp_path)
    eng.organizer.handle("I need 500 eco-friendly welcome kits for $50 each", session_id="s2")
    out = eng.organizer.handle("Swap the bottle for a steel one", session_id="s2")
    assert out.result["agent_id"] == "gifting_agent"
    assert out.decision["path"] in ("session_continuation", "fast_path", "organizer_llm")
