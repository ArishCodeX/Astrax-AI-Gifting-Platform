"""
VPC Hosting Bot (mock) - notebook page 2: "cloud service hosting bots that
provide different users with their own virtual private cloud".

Simulates deploying the Edge SI container into a dedicated VPC per tenant and
records EVERY step in the Treewinder ledger (kind "deployment"), so each
tenant's infrastructure history is tamper-evident too.

Nothing is created in any real cloud: ids, IPs and timings are simulated.
The only real actions are optional: `--build` runs `docker build` locally, and
`--target-url` runs a real HTTP health check against a running server.

Steps:  plan_vpc -> provision_vpc -> provision_instance -> build_image -> push_image
        -> deploy_container -> health_check            (any failure -> rollback)

Logging modes:
  * default  : POST each step to a running server (/v1/devops/deployments, admin login)
  * --offline: append directly to edge_si_data/treewinder_ledger.jsonl (server stopped,
               or any server picks the new blocks up on its next write)

Examples:
    python scripts/deploy_vpc.py --tenant acme-corp --admin-password <pw>
    python scripts/deploy_vpc.py --tenant acme-corp --offline
    python scripts/deploy_vpc.py --tenant beta --offline --fail-at deploy_container   # rollback demo
"""
from __future__ import annotations

import argparse
import hashlib
import ipaddress
import random
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

STEPS = ["plan_vpc", "provision_vpc", "provision_instance", "build_image", "push_image",
         "deploy_container", "health_check"]


def tenant_cidr(tenant: str) -> str:
    """Deterministic, non-overlapping-ish /16 per tenant inside 10.0.0.0/8."""
    second = int(hashlib.sha256(tenant.encode()).hexdigest(), 16) % 250 + 1
    return f"10.{second}.0.0/16"


class LedgerSink:
    def __init__(self, args):
        self.args = args
        if args.offline:
            from edge_si.treewinder.ledger import Ledger

            self.ledger = Ledger(Path(args.data_dir) / "treewinder_ledger.jsonl")
        else:
            import httpx

            self.http = httpx.Client(base_url=args.url, timeout=30)
            r = self.http.post("/v1/auth/login", json={"username": args.admin_user, "password": args.admin_password})
            if r.status_code != 200:
                sys.exit(f"login failed ({r.status_code}): {r.text}. Use --offline to log without a server.")
            self.http.headers["Authorization"] = f"Bearer {r.json()['access_token']}"

    def log(self, deployment_id: str, tenant: str, step: str, status: str, detail: Dict[str, Any]) -> str:
        if self.args.offline:
            b = self.ledger.append("deployment", deployment_id, "-", {
                "deployment_id": deployment_id, "tenant": tenant, "step": step, "status": status,
                "detail": detail, "by": "deploy_vpc.py"}, agent_id="vpc_hosting_bot", verdict=status)
            return b.hash
        r = self.http.post("/v1/devops/deployments", json={"deployment_id": deployment_id, "tenant": tenant,
                                                           "step": step, "status": status, "detail": detail})
        r.raise_for_status()
        return r.json()["hash"]


class VPCHostingBot:
    def __init__(self, args, sink: LedgerSink):
        self.a = args
        self.sink = sink
        self.dep_id = f"dep-{time.strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:6]}"
        self.ctx: Dict[str, Any] = {"tenant": args.tenant, "region": args.region}
        self.done: List[str] = []

    def _pause(self, lo: float, hi: float) -> None:
        if not self.a.fast:
            time.sleep(random.uniform(lo, hi))

    # ------------------------------------------------------------- steps
    def plan_vpc(self):
        cidr = ipaddress.ip_network(tenant_cidr(self.a.tenant))
        subnets = list(cidr.subnets(new_prefix=24))
        self.ctx.update(cidr=str(cidr), public_subnet=str(subnets[0]), private_subnet=str(subnets[1]))
        return {"cidr": str(cidr), "public_subnet": str(subnets[0]), "private_subnet": str(subnets[1]),
                "instance_type": self.a.instance_type,
                "security_group": {"ingress": ["443/tcp from load balancer", "8000/tcp from load balancer only"],
                                   "egress": ["443/tcp (model/API downloads)"], "ssh": "disabled"}}

    def provision_vpc(self):
        self._pause(0.3, 0.8)
        self.ctx["vpc_id"] = "vpc-" + uuid.uuid4().hex[:12]
        return {"vpc_id": self.ctx["vpc_id"], "nat_gateway": "nat-" + uuid.uuid4().hex[:8], "simulated": True}

    def provision_instance(self):
        self._pause(0.5, 1.2)
        net = ipaddress.ip_network(self.ctx["private_subnet"])
        self.ctx.update(instance_id="i-" + uuid.uuid4().hex[:12], private_ip=str(net[random.randint(10, 200)]))
        return {"instance_id": self.ctx["instance_id"], "private_ip": self.ctx["private_ip"],
                "type": self.a.instance_type, "disk_gb": 60, "simulated": True}

    def build_image(self):
        tag = f"edge-si:{self.dep_id}"
        if self.a.build:
            if not shutil.which("docker"):
                raise RuntimeError("--build requested but docker is not installed")
            r = subprocess.run(["docker", "build", "-t", tag, str(ROOT)], capture_output=True, text=True)
            if r.returncode != 0:
                raise RuntimeError("docker build failed: " + r.stderr[-400:])
            return {"image": tag, "built": True}
        self._pause(0.5, 1.0)
        return {"image": tag, "built": False, "note": "simulated (use --build to run docker build)"}

    def push_image(self):
        self._pause(0.3, 0.8)
        digest = "sha256:" + hashlib.sha256(self.dep_id.encode()).hexdigest()
        self.ctx["image_ref"] = f"{self.a.registry}/{self.a.tenant}/edge-si@{digest[:19]}"
        return {"image_ref": self.ctx["image_ref"], "simulated": True}

    def deploy_container(self):
        self._pause(0.4, 1.0)
        return {"instance_id": self.ctx["instance_id"], "containers": ["edge-si-api", "ollama"],
                "env": {"EDGE_SI_OLLAMA_HOST": "http://ollama:11434", "EDGE_SI_SANDBOX_MODE": "process"},
                "simulated": True}

    def health_check(self):
        if self.a.target_url:
            import httpx

            r = httpx.get(self.a.target_url.rstrip("/") + "/health", timeout=10)
            if r.status_code != 200:
                raise RuntimeError(f"health check returned {r.status_code}")
            return {"url": self.a.target_url, "real_check": True, "response": r.json()}
        self._pause(0.2, 0.5)
        return {"endpoint": f"https://{self.a.tenant}.edge-si.example/health", "status": "ok", "simulated": True}

    # --------------------------------------------------------------- run
    def run(self) -> int:
        say = lambda m: print(f"[vpc-bot] {m}")
        say(f"deployment {self.dep_id} for tenant '{self.a.tenant}' in {self.a.region}")
        self.sink.log(self.dep_id, self.a.tenant, "deployment", "STARTED", {"region": self.a.region})
        for step in STEPS:
            fn: Callable[[], Dict[str, Any]] = getattr(self, step)
            try:
                if self.a.fail_at == step:
                    raise RuntimeError(f"simulated failure in {step}")
                detail = fn()
            except Exception as exc:
                h = self.sink.log(self.dep_id, self.a.tenant, step, "FAILED", {"error": str(exc)})
                say(f"  x {step:<20} FAILED: {exc}   ledger {h[:12]}")
                self.rollback(say)
                return 1
            self.done.append(step)
            h = self.sink.log(self.dep_id, self.a.tenant, step, "OK", detail)
            say(f"  ✓ {step:<20} ledger {h[:12]}")
        h = self.sink.log(self.dep_id, self.a.tenant, "deployment", "SUCCEEDED",
                          {k: v for k, v in self.ctx.items()})
        say(f"deployment SUCCEEDED   ledger {h[:12]}")
        return 0

    def rollback(self, say) -> None:
        undone = [s for s in reversed(self.done) if s in ("deploy_container", "provision_instance", "provision_vpc")]
        h = self.sink.log(self.dep_id, self.a.tenant, "rollback", "ROLLED_BACK",
                          {"undone": undone, "vpc_id": self.ctx.get("vpc_id"), "instance_id": self.ctx.get("instance_id")})
        say(f"rolled back {undone}   ledger {h[:12]}")


def main() -> int:
    p = argparse.ArgumentParser(description="Mock VPC hosting bot for Edge SI")
    p.add_argument("--tenant", required=True)
    p.add_argument("--region", default="ap-south-1")
    p.add_argument("--instance-type", default="g5.xlarge (GPU for Ollama)")
    p.add_argument("--registry", default="registry.edge-si.example")
    p.add_argument("--url", default="http://127.0.0.1:8000", help="Edge SI server for ledger logging")
    p.add_argument("--admin-user", default="admin")
    p.add_argument("--admin-password", default="")
    p.add_argument("--offline", action="store_true", help="write the ledger file directly instead of the API")
    p.add_argument("--data-dir", default=str(ROOT / "edge_si_data"))
    p.add_argument("--build", action="store_true", help="really run docker build")
    p.add_argument("--target-url", default="", help="really health-check this URL at the end")
    p.add_argument("--fail-at", choices=STEPS, help="simulate a failure at this step (rollback demo)")
    p.add_argument("--fast", action="store_true", help="skip simulated delays")
    args = p.parse_args()
    if not args.offline and not args.admin_password:
        p.error("--admin-password is required unless --offline is used")
    return VPCHostingBot(args, LedgerSink(args)).run()


if __name__ == "__main__":
    sys.exit(main())
