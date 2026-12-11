"""Part 7 tests: DevOpsAgent self-fixing playbook, agent controls, deployments in the ledger, CI/CD files."""
import json
import subprocess
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from edge_si.config import EdgeSIConfig
from edge_si.devops.agent import DevOpsAgent, is_user_fault
from edge_si.devops.controls import AgentControls
from edge_si.engine import EdgeSIEngine
from edge_si.treewinder.bot import Treewinder
from edge_si.treewinder.ledger import Ledger

ROOT = Path(__file__).resolve().parent.parent


def _record(tw, agent, verdict, reason="total ₹1600 exceeds the requested budget ₹1500", n=1):
    for i in range(n):
        trace = [{"step": "crag", "agent_id": agent, "stage": "tool_output", "attempt": 1, "verdict": verdict,
                  "reasons": [] if verdict == "PASS" else [reason]}]
        tw.record_request(request_id=f"r{time.time_ns()}", session_id="s", route={"agent_id": agent},
                          decision={"agent_id": agent}, agent_trace=trace, global_crag=None, tokens={})


def _devops(tmp_path, **kw):
    tw = Treewinder(Ledger(tmp_path / "l.jsonl", secret=""), window=50)
    controls = AgentControls()
    return tw, controls, DevOpsAgent(tw, controls, min_samples=4, lockout_s=60, **kw)


# --------------------------------------------------------------- playbook
def test_user_caused_failures_do_not_trigger_fixes(tmp_path):
    tw, controls, dev = _devops(tmp_path)
    assert is_user_fault("solver: No hamper of 3-6 items fits a budget of 100.")
    _record(tw, "gifting_agent", "FAIL", "solver: No hamper of 3-6 items fits a budget of 100.", n=6)
    assert dev.check() == [] and controls.snapshot() == {}


def test_escalation_prompt_patch_then_safe_mode_then_lockout(tmp_path):
    tw, controls, dev = _devops(tmp_path)
    _record(tw, "gifting_agent", "PASS", n=1)
    _record(tw, "gifting_agent", "FAIL", n=4)                       # 20% pass rate
    a1 = dev.check()
    assert [a["action"] for a in a1] == ["prompt_hardening"]
    assert any("budget" in r for r in controls.prompt_patches("gifting_agent"))
    assert dev.check() == []                                       # old failures don't count again
    _record(tw, "gifting_agent", "FAIL", "products without 'eco' tag: ['N003']", n=4)
    assert [a["action"] for a in dev.check()] == ["safe_mode"] and controls.safe_mode("gifting_agent")
    _record(tw, "gifting_agent", "FAIL", n=4)
    a3 = dev.check()
    assert [a["action"] for a in a3] == ["tool_lockout"] and controls.tools_disabled("gifting_agent")
    # every action is in the tamper-evident ledger
    blocks = tw.ledger.blocks(kind="devops", newest_first=False)
    assert [b.payload["action"] for b in blocks] == ["prompt_hardening", "safe_mode", "tool_lockout"]
    assert all(b.verdict == "FIX" for b in blocks) and tw.ledger.verify().valid


def test_recovery_lifts_lockout(tmp_path):
    tw, controls, dev = _devops(tmp_path)
    dev.state["esg_agent"] = type(dev.state.get("x") or __import__("edge_si.devops.agent", fromlist=["AgentFixState"]).AgentFixState())(level=3, fixed_at=0, status="locked_out")
    controls.disable_tools("esg_agent", 60)
    _record(tw, "esg_agent", "PASS", n=5)
    acts = dev.check()
    assert acts[0]["action"] == "recovered" and not controls.tools_disabled("esg_agent")
    assert dev.status()["agents"]["esg_agent"]["status"] == "recovered"


def test_lockout_expires_by_itself():
    c = AgentControls()
    c.disable_tools("gifting_agent", 0.05)
    assert c.tools_disabled("gifting_agent")
    time.sleep(0.08)
    assert not c.tools_disabled("gifting_agent")


# ----------------------------------------------------------- live agents
def _engine(tmp_path):
    cfg = EdgeSIConfig()
    cfg.data_dir, cfg.llm_provider = tmp_path, "mock"
    cfg.devops_min_samples = 3
    return EdgeSIEngine(cfg)


def test_controls_change_live_agent_behaviour(tmp_path):
    eng = _engine(tmp_path)
    eng.controls.add_prompt_patch("quotation_agent", "Never quote a price that is not in the catalog.")
    agent = eng.runtime.get("quotation_agent")
    assert "Never quote a price" in agent.system_prompt()
    eng.controls.disable_tools("gifting_agent", 60)
    out = eng.organizer.handle("Build 300 eco gift hampers under 1500 rupees")
    assert out.result["data"]["tools_disabled"] and out.needs_human and "maintenance" in out.answer
    assert not out.cacheable


def test_safe_mode_blocks_bad_llm_args_up_front(tmp_path):
    from test_part3_crag import BadArgsLLM, _gifting
    llm = BadArgsLLM({"max_budget": 5000, "eco_only": False, "must_include": ["N003"]})
    agent = _gifting(llm)
    agent.controls = AgentControls()
    agent.controls.set_safe_mode("gifting_agent")
    res = agent.run("Build 200 hampers under 1500 rupees")
    outputs = [t for t in res.trace if t["stage"] == "tool_output"]
    assert outputs[0]["verdict"] == "PASS" and len(outputs) == 1   # no correction needed any more
    assert llm.tool_calls == 1


def test_end_to_end_broken_tool_gets_self_fixed(tmp_path, monkeypatch):
    eng = _engine(tmp_path)
    from edge_si.security import sandbox as sb

    def broken(**kw):
        raise RuntimeError("solver crashed")
    monkeypatch.setitem(sb.SANDBOX_FUNCTIONS, "optimize_hamper", (sb.HamperArgs, broken))
    for i in range(3):
        out = eng.organizer.handle(f"Build {200 + i} eco gift hampers under 1500 rupees")
        assert out.crag["final_verdict"] == "FAIL"
    acts = eng.devops.check()
    # every run crashed inside the tool -> circuit breaker goes straight to level 3 (prompt fixes can't help)
    assert acts and acts[0]["action"] == "tool_lockout" and acts[0]["agent_id"] == "gifting_agent"
    assert acts[0]["detail"]["circuit_breaker"] and eng.controls.tools_disabled("gifting_agent")
    assert eng.ledger.blocks(kind="devops")[0].payload["action"] == "tool_lockout"


def test_devops_and_deployment_api(tmp_path, monkeypatch):
    from edge_si import engine as engine_mod
    from edge_si.api.server import app

    eng = _engine(tmp_path)
    monkeypatch.setattr(engine_mod, "_engine", eng)
    c = TestClient(app)
    assert c.get("/v1/devops/status").json()["threshold"] == 0.5
    assert c.post("/v1/devops/check").json() == {"actions": []}
    eng.controls.set_safe_mode("gifting_agent")
    assert c.post("/v1/devops/reset/gifting_agent").json()["action"] == "manual_reset"
    assert not eng.controls.safe_mode("gifting_agent")
    ev = {"deployment_id": "dep-1", "tenant": "acme", "step": "provision_instance", "status": "OK",
          "detail": {"instance_id": "i-123"}}
    assert c.post("/v1/devops/deployments", json=ev).status_code == 201
    assert c.post("/v1/devops/deployments", json={**ev, "status": "HACKED"}).status_code == 422
    assert c.get("/v1/devops/deployments", params={"deployment_id": "dep-1"}).json()[0]["payload"]["step"] == "provision_instance"


# ------------------------------------------------------------- deploy bot
def test_deploy_vpc_offline_logs_every_step(tmp_path):
    r = subprocess.run([sys.executable, str(ROOT / "scripts" / "deploy_vpc.py"), "--tenant", "acme-corp",
                        "--offline", "--data-dir", str(tmp_path), "--fast"], capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr + r.stdout
    led = Ledger(tmp_path / "treewinder_ledger.jsonl", secret="")
    steps = [b.payload["step"] for b in led.blocks(kind="deployment", newest_first=False) if b.verdict == "OK"]
    assert steps[:3] == ["plan_vpc", "provision_vpc", "provision_instance"] and steps[-1] == "health_check"
    assert led.blocks(kind="deployment")[0].verdict == "SUCCEEDED" and led.verify().valid


def test_deploy_vpc_failure_rolls_back(tmp_path):
    r = subprocess.run([sys.executable, str(ROOT / "scripts" / "deploy_vpc.py"), "--tenant", "beta",
                        "--offline", "--data-dir", str(tmp_path), "--fast", "--fail-at", "deploy_container"],
                       capture_output=True, text=True, timeout=120)
    assert r.returncode == 1
    led = Ledger(tmp_path / "treewinder_ledger.jsonl", secret="")
    verdicts = [b.verdict for b in led.blocks(kind="deployment", newest_first=False)]
    assert "FAILED" in verdicts and verdicts[-1] == "ROLLED_BACK" and led.verify().valid


# ------------------------------------------------------------- CI/CD files
def test_ci_and_container_files_exist_and_are_sane():
    ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text()
    assert "pytest" in ci and "push" in ci and "docker" in ci.lower()
    df = (ROOT / "Dockerfile").read_text()
    assert "main.py" in df and "USER" in df and "HEALTHCHECK" in df
    dc = (ROOT / "docker-compose.yml").read_text()
    assert "ollama/ollama" in dc and "EDGE_SI_OLLAMA_HOST" in dc
