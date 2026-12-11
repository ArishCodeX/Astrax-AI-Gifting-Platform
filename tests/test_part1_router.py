"""Part 1 tests: embedding, cached vector layer, KV-style route cache, hybrid matching, API."""
import pytest
from fastapi.testclient import TestClient

from edge_si.agents.catalog import AgentCatalog
from edge_si.config import EdgeSIConfig
from edge_si.core.embedder import HashingEmbedder, cosine
from edge_si.core.vector_cache import VectorCache
from edge_si.engine import EdgeSIEngine


@pytest.fixture
def engine(tmp_path):
    cfg = EdgeSIConfig()
    cfg.data_dir = tmp_path
    cfg.llm_provider = "mock"
    return EdgeSIEngine(cfg)


def test_embedder_similar_prompts_closer_than_unrelated():
    e = HashingEmbedder(512)
    a = e.embed("500 eco friendly welcome kits for new employees")
    b = e.embed("eco-friendly welcome kit for 500 new joiners")
    c = e.embed("generate GST invoice for purchase order")
    assert cosine(a, b) > cosine(a, c)


@pytest.mark.parametrize(
    "prompt,agent",
    [
        ("I need 300 sustainable Diwali hampers under 1500 rupees each", "gifting_agent"),
        ("How much carbon did we offset with last month's order?", "esg_agent"),
        ("I uploaded a spreadsheet of employee names, write greeting cards", "csv_agent"),
        ("Give me a quotation with GST for 200 kits", "quotation_agent"),
    ],
)
def test_hybrid_matching_picks_right_agent(engine, prompt, agent):
    d = engine.router.route(prompt)
    assert d.source == "hybrid"
    assert d.agent_id == agent


def test_kv_route_cache_hit_on_repeat_and_near_repeat(engine):
    first = engine.router.route("I need 500 eco-friendly welcome kits for $50 each")
    again = engine.router.route("I need 500 eco-friendly welcome kits for $50 each")
    near = engine.router.route("i need 500 eco friendly welcome kits for $50 each please")
    assert again.source == "kv_cache" and again.agent_id == first.agent_id
    assert near.source == "kv_cache" and near.cache_entry_id == first.cache_entry_id
    assert engine.cache.summary()["hits"] == 2


def test_gibberish_escalates_to_organizer(engine):
    d = engine.router.route("zzqx blorf wibble")
    assert d.source == "escalate" and d.agent_id == "organizer"


def test_correction_rewrites_cached_route(engine):
    d = engine.router.route("Give me a quotation with GST for 200 kits")
    assert engine.router.correct_route(d.cache_entry_id, "esg_agent", "test")
    again = engine.router.route("Give me a quotation with GST for 200 kits")
    assert again.source == "kv_cache" and again.agent_id == "esg_agent"


def test_cross_links_and_persistence(tmp_path):
    emb = HashingEmbedder(256)
    c = VectorCache(256, persist_dir=tmp_path, cross_link_threshold=0.5)
    a = c.add("eco welcome kit for employees", emb.embed("eco welcome kit for employees"), {"agent_id": "x"})
    b = c.add("eco welcome kits for new employees", emb.embed("eco welcome kits for new employees"), {"agent_id": "x"})
    assert a.id in b.links and b.id in a.links
    reloaded = VectorCache(256, persist_dir=tmp_path)
    assert len(reloaded) == 2 and reloaded.get(a.id).links == [b.id]


def test_lru_eviction():
    emb = HashingEmbedder(64)
    c = VectorCache(64, max_entries=3)
    for i in range(5):
        c.add(f"prompt {i}", emb.embed(f"prompt number {i}"), {})
    assert len(c) == 3 and c.stats["evictions"] == 2


def test_api_endpoints(tmp_path, monkeypatch):
    from edge_si import engine as engine_mod
    from edge_si.api.server import app

    cfg = EdgeSIConfig()
    cfg.data_dir = tmp_path
    cfg.llm_provider = "mock"
    monkeypatch.setattr(engine_mod, "_engine", EdgeSIEngine(cfg, AgentCatalog()))
    client = TestClient(app)
    assert client.get("/health").json()["status"] == "ok"
    r = client.post("/v1/route", json={"prompt": "Build a festive gift hamper under budget"}).json()
    assert r["agent_id"] == "gifting_agent"
    r2 = client.post("/v1/route", json={"prompt": "Build a festive gift hamper under budget"}).json()
    assert r2["source"] == "kv_cache"
    assert client.get("/v1/cache/stats").json()["size"] == 1
    new_agent = {"id": "logistics_agent", "name": "Logistics", "description": "Tracks shipping and delivery of hampers",
                 "keywords": ["shipping", "delivery", "track", "courier"]}
    assert client.post("/v1/agents", json=new_agent).status_code == 201
    r3 = client.post("/v1/route", json={"prompt": "track courier delivery status"}).json()
    assert r3["agent_id"] == "logistics_agent"
