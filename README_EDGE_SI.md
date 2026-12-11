# Edge SI Architecture (Astrax)

Arish's hierarchical agentic backend, built in 8 parts plus the 4-part Pyramid Verse (30 agents in 3 verses with Human SI at the apex). Demo use case: B2B eco-gifting hampers.

## Part 1 (done): Cached vector layer + semantic KV-style routing

```
user prompt -> embed into vector -> cached vector layer (cross-linked vectors)
   HIT  (similar prompt seen before) -> reuse cached agent route instantly
   MISS -> hybrid semantic matching (semantic + lexical + prior)
           -> best agent, or escalate to Organizer LLM when confidence is low
   -> store prompt vector + route path + metadata back into the cached layer
```

| File | What it is |
|---|---|
| `edge_si/config.py` | All thresholds and weights (override with `EDGE_SI_*` env vars) |
| `edge_si/core/embedder.py` | Prompt -> vector. Offline hashing embedder; optional sentence-transformers |
| `edge_si/core/vector_cache.py` | Cached layer: cross-linked vectors, TTL + LRU eviction, saved to `edge_si_data/` |
| `edge_si/core/router.py` | Semantic router: KV route cache, hybrid matching, Organizer escalation, route correction |
| `edge_si/agents/catalog.py` | Agent profiles: Gifting, ESG, CSV/Greeting, Quotation |
| `edge_si/engine.py` | Wires all layers together (later parts plug in here) |
| `edge_si/api/server.py` | FastAPI endpoints |
| `run_server.py` | Run this in PyCharm to start the server |
| `tests/conftest.py` | Test setup (auth off + inline sandbox for Parts 1-4) |
| `tests/` | 269 tests (Parts 1-8 + Pyramid Verse: Cyber Triangle, AD and Dynamic Routing Verses, Pyramid Apex, P0 fixes) |

## Part 2 (done): Model layer, Token Minimizer, Organizer LLM

```
prompt -> router (Part 1)
   cache hit / confident match -> FAST PATH, Organizer LLM is skipped (0 routing tokens)
   unsure -> Organizer LLM sees only top-3 agents + compressed history -> JSON decision
          -> decision written back into the cache (next similar prompt = cache hit)
          -> bad JSON / unknown agent -> router's best guess; follow-up -> previous agent
-> sub-agent (own system prompt, token-minimized context) -> answer + trace + token counts
```

| File | What it is |
|---|---|
| `edge_si/llm/base.py` | `LLMClient` interface every provider implements |
| `edge_si/llm/providers.py` | Ollama (default), OpenAI, Gemini (plain HTTP), offline Mock |
| `edge_si/llm/factory.py` | Picks provider from `EDGE_SI_LLM_PROVIDER`; falls back to Mock if the model is down |
| `edge_si/llm/token_minimizer.py` | Context compressor: dedupe, keep recent turns, drop irrelevant history, trim long messages, fit a token budget |
| `edge_si/agents/base.py` | Sub-agent runtime (Part 3 adds tools + CRAG per agent) |
| `edge_si/organizer/organizer.py` | Organizer LLM supervisor |
| `edge_si/organizer/memory.py` | Per-session chat memory |
| `.env.example` | How to switch Ollama / OpenAI / Gemini |

Switch model: set `EDGE_SI_LLM_PROVIDER=ollama|openai|gemini|mock` (see `.env.example`).
Before the demo: `ollama pull llama3` (or `qwen2.5`) and keep Ollama running.

New endpoints: `POST /v1/chat` `{"prompt", "session_id"}`, `GET /v1/llm/status`, `GET/DELETE /v1/sessions/{id}`

## Part 3 (done): Per-agent CRAG + real tools

```
Gifting Agent:  LLM picks tool + args -> retrieve products -> grade retrieval
                -> OR-Tools CP-SAT knapsack -> GRADER (exists in catalog? eco tag? within the
                   user's budget? stock?) -> FAIL: re-prompt LLM with reasons + guardrails -> retry (max 3)
ESG Agent:      hamper from request ids or this session's last hamper -> drop hallucinated ids
                -> ESG calculator -> GRADER (recompute from catalog, no negatives, has ESG data)
Every CRAG check -> trace entry {"step":"crag","agent_id","stage","attempt","verdict":"PASS|FAIL","reasons","action"}
```

| File | What it is |
|---|---|
| `edge_si/data/products.py` | Product catalog (22 items, 4 deliberately non-eco) + semantic retrieval |
| `edge_si/tools/base.py` | Tool + ToolRegistry (LLM-chosen tools, arg validation, hallucinated args dropped) |
| `edge_si/tools/hamper_optimizer.py` | OR-Tools CP-SAT 0/1 knapsack (budget, weight, item count, variety, stock) |
| `edge_si/tools/esg_calculator.py` | Carbon + plastic saved, equivalents, formula version |
| `edge_si/tools/parsing.py` | Budget (₹ / $), quantity, product-id parsing = grader's source of truth |
| `edge_si/crag/base.py` | Grade + CRAGTrace shared by all agents |
| `edge_si/agents/tool_agent.py` | Base class: LLM decides which tool to call |
| `edge_si/agents/gifting.py` | Gifting Agent + its CRAG loop |
| `edge_si/agents/esg.py` | ESG Agent + its CRAG loop |

New endpoints: `GET /v1/products`, `POST /v1/tools/optimize-hamper`, `POST /v1/tools/esg`.
`/v1/chat` now also returns `crag` (final verdict, corrections) and CRAG entries inside `trace`.

## Part 4 (done): Treewinder ledger + global CRAG

```
request -> router -> Organizer -> agent (+ its own CRAG)
        -> GLOBAL CRAG (Organizer): agent CRAG passed? every figure grounded in tool data / request / catalog?
                                    no PII leaked? (+ warnings: relevance, Treewinder says agent degraded)
              FAIL -> re-run agent with a grounding instruction -> still bad: warn / redact / flag for human
        -> TREEWINDER writes route, decision, every agent CRAG check and the global verdict
           into a hash-chained ledger (HMAC-signed if EDGE_SI_LEDGER_KEY is set) and returns a receipt
        -> Treewinder keeps per-agent health (pass rate, corrections, top failure reasons) for the Organizer
```

| File | What it is |
|---|---|
| `edge_si/treewinder/ledger.py` | Append-only hash chain, JSONL on disk, `verify()` finds edited / deleted / reordered blocks |
| `edge_si/treewinder/bot.py` | Treewinder bot: records every request, receipts, per-agent CRAG health report |
| `edge_si/crag/global_crag.py` | Organizer-level CRAG: grounding, PII, agent-CRAG status, corrective re-run |

`/v1/chat` now also returns `global_crag`, `needs_human` and `ledger` (the receipt).
New endpoints: `GET /v1/treewinder/report`, `GET /v1/ledger`, `GET /v1/ledger/verify`, `GET /v1/ledger/receipt/{request_id}`.
Ledger file: `edge_si_data/treewinder_ledger.jsonl`. Keep the same `EDGE_SI_LEDGER_KEY` for a ledger's whole life.

Demo idea: open the ledger file, change one `"PASS"` to `"FAIL"`, then call `/v1/ledger/verify` live.

## Part 5 (done): Security - JWT auth, Antibot, sandbox

```
request -> JWT check (admin | buyer) -> rate limit (30/min per user)
        -> ANTIBOT scans the prompt BEFORE the router:
             normalise (Unicode, zero-width chars, l33t-speak, base64 payloads)
             + weighted attack signatures (override, role hijack, prompt leak, malware, code exec,
               data exfiltration, delimiter injection, tool abuse) + similarity to known attacks
           BLOCKED -> 403, never reaches cache/LLM/agents, logged as a "security" block in the ledger
        -> router -> Organizer -> agents -> tools run in the SANDBOX
             allowlisted functions only, strict input schemas, separate worker process,
             timeout kill + restart, CPU/memory caps on Linux/macOS, secrets stripped from its env
```

| Role | Can use |
|---|---|
| buyer | `/v1/chat`, `/v1/products`, `/v1/tools/*`, `/v1/agents` (read), own `/v1/sessions/{id}` |
| admin | everything, incl. `/v1/ledger*`, `/v1/treewinder/report`, `/v1/security/logs`, `/v1/cache/*`, `/v1/route*`, users |

| File | What it is |
|---|---|
| `edge_si/security/auth.py` | Users (PBKDF2 hashes), JWT issue/verify/revoke, login lockout |
| `edge_si/security/antibot.py` | Prompt-injection / abuse scanner |
| `edge_si/security/ratelimit.py` | Per-user sliding-window rate limit |
| `edge_si/security/sandbox.py` | Isolated tool execution |
| `edge_si/api/deps.py` | `current_user`, `require_admin`, `require_buyer`, `rate_limited` |

Login: first start prints the admin password in the console (or set `EDGE_SI_ADMIN_PASSWORD`).
In `/docs` click **Authorize**, enter the username and password. Buyers sign up at `POST /v1/auth/signup`.

New endpoints: `POST /v1/auth/token|login|signup|logout`, `GET /v1/auth/me`, `GET|POST /v1/auth/users`,
`POST /v1/auth/users/{u}/disable`, `GET /v1/security/logs`, `POST /v1/security/scan`.

## Part 6 (done): Tri-traffic management + anti-latency

```
POST /v1/chat
  FAST       secondary cached organizer: verified answer for a similar prompt with the SAME numbers,
             new conversation only -> served instantly (0 tokens), session state copied, ledger "cache_hit"
  COALESCED  a similar prompt is already running -> wait on its lock, then take its cached answer
  STANDARD   up to 4 requests through the full pipeline at once
  SLOW       standard full -> FIFO overflow queue (up to 32 waiting, 30 s max)
  SHED       queue full -> 503 + Retry-After (no crash)
Inside the pipeline the LLM guard lets at most 2 calls into the model at once; the rest wait in line.
/v1/tools/* and /v1/route go through the same gate via middleware.
```

| File | What it is |
|---|---|
| `edge_si/traffic/secondary_organizer.py` | Response cache + single-flight request coalescing |
| `edge_si/traffic/gate.py` | 3-lane traffic gate with load shedding |
| `edge_si/traffic/monitor.py` | Active requests, latency percentiles, lanes + ASGI middleware |
| `edge_si/llm/factory.py` | LLM concurrency guard (queue in front of the model) |
| `scripts/load_test.py` | Live demo: thundering herd + request storm |

Only answers that passed every check are shared: global CRAG PASS, agent CRAG PASS, no human review,
not from the CSV (personal data) agent, and not dependent on an earlier conversation.

New endpoints: `GET /v1/system/load`, `DELETE /v1/system/response-cache` (admin). Every chat reply has an
`X-Edge-Lane` header and a `lane` field.

Demo: `python scripts/load_test.py --admin-password <pw>` while the server runs.

### Part 6 upgrade: parallel Sub-Organizer Pool + per-agent locks

```
Traffic Gate (5 standard slots, slow lane, shed)
   -> OrganizerPool: sub-organizer-1 ... sub-organizer-5 (any free one takes the request)
        -> Antibot -> router -> decide
        -> AGENT LOCK {"gifting_agent": FairLock, "esg_agent": FairLock, ...}
             same agent      -> FIFO queue (2nd Gifting waits for the 1st)
             different agent -> fully parallel (Gifting, ESG, Quotation at the same time)
        -> agent + CRAG -> global CRAG (inside the lock) -> Treewinder ledger
Requests in the same conversation are also serialised (they share session state).
```

| File | What it is |
|---|---|
| `edge_si/organizer/pool.py` | OrganizerPool of parallel sub-organizers |
| `edge_si/traffic/agent_locks.py` | FairLock (FIFO) + AgentLockRegistry with wait-time metrics and timeout (-> 503) |

`/v1/system/load` adds `organizer_pool_active`, `organizer_pool_queued`, `agent_lock_wait_times`, `organizer_pool`, `agent_locks`.
Every chat reply has `sub_organizer` and `agent_lock_wait_ms`.
Demo: `python scripts/load_test.py --admin-password <pw> --only-locks`

## Part 7 (done): DevOps, self-fixing agents, CI/CD, VPC hosting bot

**DevOpsAgent** (`edge_si/devops/agent.py`) watches the Treewinder health of every agent every 30 s.
When an agent's pass rate drops below 50% (at least 5 runs), it runs a self-fix playbook and writes a
`devops` block to the ledger for every action:

| Level | Action | Effect |
|---|---|---|
| L1 | `prompt_hardening` | adds a patch to the agent's system prompt, built from its top failure reasons |
| L2 | `safe_mode` | temperature 0, Gifting forces eco-only, clamps to the buyer budget, drops must-include items |
| L3 | `tool_lockout` | disables the agent's tools for 10 minutes; requests get a safe answer with `needs_human=true` |
| - | `recovered` | pass rate back above 80%: controls are removed |

Failures caused by the request itself (for example an impossible budget) are not counted against the agent,
and after each fix only new runs are judged, so one bad hour can't keep escalating.

Endpoints (admin only): `GET /v1/devops/status`, `POST /v1/devops/check`, `POST /v1/devops/reset/{agent_id}`,
`POST /v1/devops/deployments`, `GET /v1/devops/deployments`.

**CI/CD**: `.github/workflows/ci.yml` runs the whole test suite on Python 3.11 and 3.12 on every push and PR,
runs the end-to-end demo and a mock deploy as a smoke test, then builds the Docker image and validates `docker-compose.yml`.

**One-click deployment**:

```bash
docker compose up -d --build     # api on :8000, ollama on :11434, model pulled automatically
```

There is no Redis service: caches, queues and locks are in-process and the ledger is a JSONL file on a volume,
so nothing in Edge SI uses Redis.

**VPC hosting bot** (`scripts/deploy_vpc.py`) simulates plan VPC, provision VPC, provision instance, build image,
push image, deploy container and health check, logging every step to the ledger. A failure rolls back what was created.

```bash
python scripts/deploy_vpc.py --tenant acme-gifts --admin-password ChangeMe123   # logs through the running API
python scripts/deploy_vpc.py --tenant acme-gifts --offline --fast                 # writes the ledger file directly
python scripts/deploy_vpc.py --tenant acme-gifts --offline --fail-at push_image  # rollback demo
```

## Part 8 (done): Human SI edge layer (CEO agent) + main.py wiring

**Human SI** (`edge_si/human_si/queue.py`) is the final override. Every answer that comes back with
`needs_human: true` (a DevOps tool lockout, an agent that failed its own CRAG, a global CRAG flag) becomes a
ticket. The buyer is told the ticket id in the same reply. Tickets are `human_si` ledger blocks (verdict
`QUEUED`), so the queue is rebuilt from the ledger after a restart.

| Endpoint | Who | What |
|---|---|---|
| `GET /v1/human_si/queue?status=OPEN\|RESOLVED\|ALL` | admin (CEO) | tickets, lockouts first, then oldest; plus stats |
| `POST /v1/human_si/resolve` | admin (CEO) | answer the query and/or build the hamper by hand |
| `GET /v1/human_si/tickets/{id}` | the buyer who asked (or admin) | status and the human's answer |

A hand-built hamper is checked against the real catalog: unknown product ids are rejected (422), and going
over budget, non-eco items or low stock return 409 until the CEO sends `acknowledge_warnings: true`. The
system prices it (unit price, order total, ESG impact), adds the answer to the buyer's conversation and writes
a `human_si` block with verdict `HUMAN_OVERRIDE`.

```json
POST /v1/human_si/resolve
{"ticket_id": "HSI-de5e66cc", "product_ids": ["P002", "P004", "P006", "P007"],
 "answer": "Sorry for the wait, I've put this one together myself.", "note": "solver down after release 2.3.1"}
```

**DevOps circuit breaker**: if every recent run of an agent crashed inside its tool (crash, sandbox kill,
timeout), prompt fixes can't help, so the DevOpsAgent goes straight to the level 3 tool lockout.
Set `EDGE_SI_DEVOPS_CIRCUIT_BREAKER=false` to always escalate one level at a time.

**main.py** boots everything and prints one status line per part:

```bash
python run_server.py                       # same as python main.py
python main.py --provider mock             # no Ollama needed
python main.py --provider ollama --model qwen2.5 --reload
```

**End-to-end demo** (`scripts/e2e_demo.py`, also runs in CI): a buyer asks for a hamper 5 times while the
solver is broken, the DevOpsAgent locks the Gifting agent out, the next request lands in the Human SI queue,
the CEO builds the hamper by hand, the fix is deployed and the agent answers on its own again, and the ledger
still verifies.

```bash
python scripts/e2e_demo.py
```

## Pyramid Verse, step 1: Fusion 10-agent swarm + Zenith auto-scaler

**Fusion engine** (`edge_si/fusion/`): six new specialists join Gifting, ESG, CSV and Quotation: Shipping, Tax,
Inventory, Vendor, Greeting Card and Compliance. Each has its own deterministic tool, its own CRAG grader and
corrective retry, its own lock and its own DevOps health record. See [docs/fusion_swarm.md](docs/fusion_swarm.md).

**Journe 2.0** (`edge_si/fusion/journe.py`) is the shared memory stack: one per conversation. Agents never call
each other; they publish results (hamper, shipping, tax, ...) and read what they need. Each fact records which
agent wrote it and when. `GET /v1/fusion/memory/{session_id}` shows it; `GET /v1/fusion/agents` lists the swarm.

A Compliance block (gift value cap, banned item, an eco claim the items can't back) sets `needs_human`, so the
hamper goes to the CEO's Human SI queue with reason `compliance_review`.

**Zenith** (`edge_si/traffic/zenith.py`) runs in the background every 5 seconds:

- **Heated** (slow queue at least 75% full, or requests shed since the last check): logs a `SCALE_REQUEST` block,
  then adds sub-organizers one at a time up to 8 on its own (gate slots follow the pool size).
- **Above 8** (the Apex): `needs_human: true`, a high-priority approval ticket goes to the Human SI queue, and
  nothing is provisioned until the CEO approves (`POST /v1/human_si/resolve` with `"decision": "approve"`).
  At 10 sub-organizers, a further heat spike asks for a server replica (a mock microservice instance), which
  always needs approval.
- **Calm** for 60 seconds: replicas are stopped first, then the extra sub-organizers are removed one at a time
  back to 5. A busy sub-organizer finishes its request before it leaves.
- Every step is a `zenith` ledger block. Approvals arriving after 15 minutes are logged `EXPIRED` and not applied.

Endpoints: `GET /v1/zenith/status`, `POST /v1/zenith/check` (admin).

```bash
python scripts/zenith_demo.py    # a real traffic spike: 5 -> 8 on its own, CEO approves 10, back to 5
```

## Pyramid Verse Part 1: Cyber Triangle Verse (SASE, CSMA, ZTA)

`edge_si/cyber_verse/` adds 10 security agents. The `CyberVerseOrchestrator` runs them on every
`/v1/chat` request BEFORE the FAST lane and the traffic gate, and again on the finished answer.

| # | Agent | Triangle | Job |
|---|-------|----------|-----|
| 1 | AuthAgent | ZTA | verified identity + role policy per path (deny by default); verifies every internal token |
| 2 | TokenIssuerAgent | SASE | HMAC-SHA256 internal tokens `esi1.<claims>.<sig>`: audience-bound, short-lived, single-use, rotatable |
| 3 | AnomalyDetector | CSMA | embeds each user's prompts; many unrelated questions in 60 s = probing (FLAG at 5, 429 at 8) |
| 4 | ThreatIntelAgent | CSMA | local jailbreak signature feed (DAN, developer mode, AIM, ...), leetspeak / spaced-letter aware |
| 5 | PIIRedactor | ZTA | removes phone, email, Aadhaar (Verhoeff), card (Luhn), PAN, UPI, PIN code, names before any LLM |
| 6 | DataLossPrevention | ZTA | no ledger hashes, tokens, secrets or system-prompt text in answers (buyers: in any field) |
| 7 | SandboxGuardian | CSMA | watches sandbox workers (psutil): child process or idle CPU spike = worker killed |
| 8 | RateLimitArbiter | SASE | trust score 0-100 picks the per-minute limit (1.5x / 1x / 1/3 / 2) |
| 9 | FirewallAgent | SASE | blocks users/IPs; 5 user-caused strikes in 10 min = 15 min block |
| 10 | AuditAgent | CSMA | every decision written as a `security_verse` block in the Treewinder ledger |

Ingress order: firewall -> auth -> arbiter -> threat intel -> anomaly -> PII -> guardian -> ingress pass -> audit.
The first BLOCK stops the request; the rest are logged as SKIP. Inside the pipeline the `InternalMesh`
means no sub-organizer can run an agent, and no agent can call a tool, without a token from the
TokenIssuerAgent (agent grant 300 s, tool token 10 s, single use).

Admin endpoints: `GET /v1/cyber_verse/status`, `GET /v1/cyber_verse/audit`, `POST /v1/cyber_verse/firewall`,
`DELETE /v1/cyber_verse/firewall/{kind}/{value}`, `POST /v1/cyber_verse/threat_intel`.

Limits: the name detector is rule-based (cue words), not an ML NER model; the threat feed is a sample
list you extend locally; SandboxGuardian needs `psutil` (in requirements) to watch CPU.

## Pyramid Verse Part 2: AD Verse (Claritus 2.0, Mini Zenith, Flourish)

`edge_si/ad_verse/` adds 10 infrastructure agents. The Cyber Verse is a gate in front of the pipeline;
the AD Verse runs ALONGSIDE the sub-organizer pool and changes how it works. Every action is an
`ad_verse` block in the Treewinder ledger.

| # | Agent | Group | Job |
|---|-------|-------|-----|
| 1 | ClaritusCore | Claritus 2.0 | live state: active requests, pool size, health of every verse; logs health changes |
| 2 | MiniZenith | Mini Zenith | an agent's lock wait > 500 ms -> isolated duplicate of THAT agent (`gifting_agent@mz1`); requests take the least-loaded lane; idle duplicates retire |
| 3 | FlourishAgent | Flourish | restarts dead monitors, replaces hung sub-organizers, restarts broken sandbox workers, kills orphaned ones |
| 4 | MemoryAllocator | Claritus 2.0 | Journe 2.0 capped at 50 facts per conversation, oldest evicted |
| 5 | CPUVGovernor | Mini Zenith | CPU >= 85%: TokenMinimizer budget and LLM output window halved; restored below 70% |
| 6 | CacheOptimizer | Mini Zenith | every 5 min prunes cache entries older than 1 h or never hit after 10 min |
| 7 | DBSharder | Mini Zenith | (mock) catalog sharded by category; a category search scans one shard; 1000-product simulation |
| 8 | ReplicaManager | Flourish | heartbeats for Zenith's mock replicas; a silent replica is removed after 15 s |
| 9 | StateReconciler | Claritus 2.0 | checkpoints Journe before every agent run; a tool crash half-way (or an exception) rolls it back |
| 10 | RollbackAgent | Claritus 2.0 | DevOps prompt hardening that failed, or a failed deployment -> previous system prompt + bad cache entries cleared |

Admin endpoints: `GET /v1/ad_verse/status`, `GET /v1/ad_verse/claritus`, `POST /v1/ad_verse/tick`,
`GET /v1/ad_verse/actions`, `POST /v1/ad_verse/rollback/{agent_id}`, `GET /v1/ad_verse/shards`,
`POST /v1/ad_verse/replicas/{id}/hang`, `GET /v1/ad_verse/checkpoints/{session_id}`.

Limits: duplicates and replicas live in this process (no real containers); DBSharder is a simulation
over an in-memory catalog; Python threads can't be killed, so a hung sub-organizer is replaced, not stopped.

## Pyramid Verse Part 3: Dynamic Routing Verse (AurX, MemX, CerX)

`edge_si/dynamic_verse/` adds 10 intelligence agents inside the Organizer pipeline. Every action is a
`dynamic_verse` block in the Treewinder ledger (the request id is kept in the payload as `for_request`).

| # | Agent | Group | Job |
|---|-------|-------|-----|
| 1 | IntentClassifier | AurX | two-tier zero-shot intent before the router: tier 1 embeds each task clause and compares it with every agent's description, examples and keywords (>= 0.75 with a clear lead routes instantly); 0.5-0.75 is ambiguous and the LLM classifies it into JSON `{agent_id, confidence, reasoning}`; below 0.5 nothing is guessed. Several task clauses = a multi-agent request |
| 2 | SemanticRouterV2 | AurX | first message, no intent found, router's top two agents tied and unsure -> a clarifying question instead of a guess |
| 3 | FallbackRouter | AurX | 3 agent-caused failures in a row -> requests go to a backup agent (quotation->gifting, inventory<->vendor) or a failed answer goes straight to Human SI; one probe a minute; user-caused failures don't count |
| 4 | TimeTravelerAgent | AurX | a Journe 2.0 version after every turn; "go back to the previous hamper", "restore the original hamper", "go back 2 steps" |
| 5 | ContextCompressor | MemX | inside the TokenMinimizer: older turns that don't fit are summarised abstractively by the LLM (Ollama/OpenAI) into exactly 2 dense sentences that keep every budget number and product ID (one corrective retry, then enforced); extractive only when the LLM fails |
| 6 | StateSyncer | MemX | a MiniZenith duplicate gets the original's wiring at spawn and is bound to the same Journe object on every run |
| 7 | HallucinationChecker | CerX | before global CRAG: every claim in the answer is checked by an NLI cross-encoder (`cross-encoder/nli-MiniLM2-L6-H768`) against the user's prompt + the tool's JSON output, plus a maths check (each number must be in the tool output or derivable from it: a x b, a + b, a - b, a / b, %); a contradiction or an ungrounded number = UNSUPPORTED -> Human SI |
| 8 | TaskPrioritizer | CerX | multi-task prompt -> DAG (gifting before shipping before tax...), run level by level; independent nodes of one level (e.g. Gifting + Greeting cards) run in parallel threads (`ThreadPoolExecutor`), each on a deep copy of Journe 2.0, merged back under a lock; a failed hard dependency skips its dependants |
| 9 | CrossAgentCommunicator | CerX | an agent asks another directly (Tax asks Shipping "including shipping charges"); scratch state, nothing written to Journe |
| 10 | ResultSynthesizer | CerX | DAG answers merged into one response with an order-summary table (hampers + shipping + GST = total payable) |

Endpoints: `GET /v1/dynamic_verse/status`, `GET /v1/dynamic_verse/actions`, `POST /v1/dynamic_verse/plan` (DAG preview),
`GET /v1/dynamic_verse/versions/{session_id}`, `POST /v1/dynamic_verse/ask`, `POST /v1/dynamic_verse/fallback/{agent_id}/reset`.

Production settings (all in `.env.example`): `EDGE_SI_INTENT_ROUTE_THRESHOLD` (0.75), `EDGE_SI_INTENT_LLM_THRESHOLD`
(0.5), `EDGE_SI_DAG_MAX_PARALLEL` (4; 1 = sequential), `EDGE_SI_NLI_ENABLED`, `EDGE_SI_NLI_MODEL`.

Notes:
- The NLI model needs `pip install sentence-transformers` (it downloads ~300 MB from Hugging Face the first time and
  is loaded in the background at server start). Without it the checker runs the maths check only and logs one
  `nli_unavailable` (DEGRADED) block.
- With the default `hashing` embedder, tier 1 similarity is lexical (word + character n-grams; amounts are ignored).
  For true semantic matching set `EDGE_SI_EMBEDDER=sentence-transformers`; the thresholds stay the same.
- Parallel DAG nodes run in threads: the agents' tools (OR-Tools, sandbox) release the GIL, and LLM calls are I/O,
  so independent nodes really overlap (`tests/test_dynamic_verse.py::test_parallel_dag_nodes_execute_at_the_same_time`).

## Pyramid Verse Part 4: the Pyramid Apex (30 agents, Human SI on top)

`edge_si/apex/` puts the three verses and Human SI into one pyramid:

```
                         Human SI  (apex: the CEO override queue every verse escalates to)
                 ┌───────────────────────┴───────────────────────┐
           AD Verse (left)          Organizer core           Dynamic Routing Verse (right)
     Claritus 2.0 | Mini Zenith    router, sub-organizers,      AurX | MemX | CerX
           | Flourish              Fusion swarm, CRAG, ledger
                 └───────────────────────┬───────────────────────┘
                    Cyber Triangle Verse  (base: ZTA | SASE | CSMA, every request passes through it)
```

| File | What it is |
|---|---|
| `edge_si/apex/registry.py` | The 30 agents: verse, sub-group, role, and how each runs (inline, background loop, event) |
| `edge_si/apex/apex.py` | `PyramidApex`: health, metrics and live threads of all 30 agents, the Human SI apex, the core |
| `edge_si/apex/escalation.py` | Which verse, which verse agent and which failed agent sent a ticket to Human SI |
| `edge_si/apex/mermaid.py` | The Mega-Mermaid diagram, generated from the registry (`docs/pyramid_verse.mmd`, `.png`) |

### The 30 agents

| # | Agent | Verse | Group | Runs | Job |
|---|-------|-------|-------|------|-----|
| 1 | Auth (`auth`) | Cyber Triangle Verse (base) | ZTA | inline | verifies every caller's identity and role against the path policy |
| 2 | PII Redactor (`pii_redactor`) | Cyber Triangle Verse (base) | ZTA | inline | removes personal data from prompts before any agent sees them |
| 3 | DLP (`dlp`) | Cyber Triangle Verse (base) | ZTA | inline | scrubs secrets, hashes and leaked system prompts from every answer |
| 4 | Token Issuer (`token_issuer`) | Cyber Triangle Verse (base) | SASE | inline | signs short-lived grants for every internal agent and tool call |
| 5 | Rate Limit Arbiter (`rate_limit_arbiter`) | Cyber Triangle Verse (base) | SASE | inline | trust score 0-100 sets each user's rate limit |
| 6 | Firewall (`firewall`) | Cyber Triangle Verse (base) | SASE | inline | strikes and time-boxed blocks for users and IPs |
| 7 | Anomaly Detector (`anomaly_detector`) | Cyber Triangle Verse (base) | CSMA | inline | flags and cools down abnormal request bursts |
| 8 | Threat Intel (`threat_intel`) | Cyber Triangle Verse (base) | CSMA | inline | matches prompts against a signature feed of known attacks |
| 9 | Sandbox Guardian (`sandbox_guardian`) | Cyber Triangle Verse (base) | CSMA | background | watches the tool sandbox workers and kills runaways |
| 10 | Audit (`audit`) | Cyber Triangle Verse (base) | CSMA | inline | writes every security decision to the ledger |
| 11 | Claritus Core (`claritus_core`) | AD Verse (left) | Claritus 2.0 | background | live state and health of every verse |
| 12 | Memory Allocator (`memory_allocator`) | AD Verse (left) | Claritus 2.0 | background | caps each conversation's Journe 2.0 at 50 keys |
| 13 | State Reconciler (`state_reconciler`) | AD Verse (left) | Claritus 2.0 | event | checkpoints Journe before each agent and rolls back a crash |
| 14 | Rollback Agent (`rollback_agent`) | AD Verse (left) | Claritus 2.0 | event | rolls back bad deployments and hardens locked-out agents |
| 15 | Mini Zenith (`mini_zenith`) | AD Verse (left) | Mini Zenith | background | agent-level scaling: a queued agent gets isolated duplicates |
| 16 | CPU-V Governor (`cpuv_governor`) | AD Verse (left) | Mini Zenith | background | throttles LLM work above 85% CPU |
| 17 | Cache Optimizer (`cache_optimizer`) | AD Verse (left) | Mini Zenith | background | prunes stale and never-hit cache entries |
| 18 | DB Sharder (`db_sharder`) | AD Verse (left) | Mini Zenith | event | splits the product catalog into category shards |
| 19 | Flourish (`flourish`) | AD Verse (left) | Flourish | background | restarts dead services and replaces hung sub-organizers |
| 20 | Replica Manager (`replica_manager`) | AD Verse (left) | Flourish | background | removes server replicas that stop sending heartbeats |
| 21 | Intent Classifier (`intent_classifier`) | Dynamic Routing Verse (right) | AurX | inline | two-tier zero-shot intent: embedding, then LLM JSON |
| 22 | Semantic Router V2 (`semantic_router_v2`) | Dynamic Routing Verse (right) | AurX | inline | asks a clarifying question instead of guessing |
| 23 | Fallback Router (`fallback_router`) | Dynamic Routing Verse (right) | AurX | inline | a failing agent hands over to its backup or to Human SI |
| 24 | Time Traveler (`time_traveler`) | Dynamic Routing Verse (right) | AurX | inline | restores an earlier Journe 2.0 version on request |
| 25 | Context Compressor (`context_compressor`) | Dynamic Routing Verse (right) | MemX | inline | 2-sentence abstractive summary of old history |
| 26 | State Syncer (`state_syncer`) | Dynamic Routing Verse (right) | MemX | event | binds agent duplicates to the same Journe state |
| 27 | Hallucination Checker (`hallucination_checker`) | Dynamic Routing Verse (right) | CerX | inline | NLI + maths check of every claim before global CRAG |
| 28 | Task Prioritizer (`task_prioritizer`) | Dynamic Routing Verse (right) | CerX | inline | multi-task DAG; independent nodes run in parallel |
| 29 | Cross-Agent Communicator (`cross_agent_communicator`) | Dynamic Routing Verse (right) | CerX | inline | lets one agent ask another directly |
| 30 | Result Synthesizer (`result_synthesizer`) | Dynamic Routing Verse (right) | CerX | inline | merges DAG answers into one response |

### Mega-dashboard: `GET /v1/apex/status` (admin)

One call returns everything the React frontend needs to draw the pyramid:

- `pyramid`: 30 agents, overall health, counts by health, active threads, open escalations.
- `apex`: Human SI stats (`open_by_verse`, `open_by_failed_agent`), the open tickets, the trigger map.
- `verses.cyber|ad|dynamic`: name, position (base / left / right), health (the worst of its agents),
  its 3 sub-groups, active threads, open escalations, and verse metrics (AD loop ticks, Cyber stats, DAG parallelism).
- `agents[]`: per agent `health` (healthy / degraded / critical / stopped / disabled) with `health_reasons`,
  `metrics` (its live counters), `last_action`, `threads` and `escalations_open`.
- `core`: sub-organizer pool, the 10 business agents with their DevOps state, ledger size and chain check, LLM.
- `threads`: every live thread grouped by name, and the 4 background loops (`ad-verse`, `sandbox-guardian`,
  `devops-agent`, `zenith`).

`threads.active` is measured, not estimated: each call samples every live thread's stack (`sys._current_frames`)
and lists the threads currently running one of that agent's methods (for example the `dag-l0_*` workers of a parallel
DAG level inside TaskPrioritizer). `threads.background` is the loop thread a background agent runs on.

Health rules: an `ERROR` from the agent in the last 5 minutes = critical; a background agent whose loop isn't
running = stopped (the loops start with the server); then per agent: sandbox incidents, no valid signing key,
LLM throttled by the CPU governor, agents waiting for hardening, tripped agents in the FallbackRouter, NLI model
missing or more than 30% unsupported answers, failing LLM summaries.

More: `GET /v1/apex/agents/{agent_id}`, `GET /v1/apex/escalations?verse=cyber|ad|dynamic&agent=...`,
`GET /v1/apex/diagram` (the Mermaid source), `GET /v1/human_si/queue?verse=...`.

### Human SI override: which verse escalated it, and which agent failed

Every ticket now carries `verse`, `trigger`, `detected_by` (the verse agent that caught it), `failed_agent`
and `escalation` (layer, evidence, and the path `failed agent -> detector -> verse -> human_si`).
The fields are stored in the ledger, so they survive a restart; tickets queued before Part 4 are attributed from
their reason when the queue is rebuilt.

| Trigger | Verse | Layer | Detected by |
|---|---|---|---|
| `hallucination_flag` | Dynamic Routing Verse | CerX | `hallucination_checker` |
| `agent_crag_failed` | Dynamic Routing Verse | CerX | `agent_crag` |
| `global_crag_flag` | Dynamic Routing Verse | CerX | `global_crag` |
| `fallback_exhausted` | Dynamic Routing Verse | AurX | `fallback_router` |
| `tool_lockout` | AD Verse | Claritus 2.0 | `devops_agent` |
| `state_rollback` | AD Verse | Claritus 2.0 | `state_reconciler` |
| `zenith_scaling` | AD Verse | Mini Zenith | `zenith` |
| `compliance_review` | Cyber Triangle Verse | CSMA | `compliance_agent` |
| `dlp_withheld` | Cyber Triangle Verse | ZTA | `dlp` |

Notes on the mapping: CRAG failures are Dynamic Verse escalations because CRAG is the last step of the CerX
verification chain (HallucinationChecker runs right before global CRAG). Zenith pool scaling reports through the AD
Verse next to Mini Zenith (agent scaling). Gift-policy / greenwashing compliance reports through the Cyber Verse as
governance. New in Part 4: when DLP has to withhold an answer that repeated internal instructions, the buyer would
otherwise get nothing, so the Cyber Verse opens a Human SI ticket (the leaked text is not stored in it).
In a multi-agent DAG the ticket names the node that needed a human, not the last node.

### The Mega-Mermaid diagram

Generated from the registry by `python -m edge_si.apex.mermaid` (a test keeps `docs/pyramid_verse.mmd` in sync).
Rendered: `docs/pyramid_verse.png`.

```mermaid
flowchart TD
    %% Pyramid Verse - generated by edge_si/apex/mermaid.py from edge_si/apex/registry.py
    subgraph APEX["APEX - Human SI (CEO override queue)"]
        HSI{{"Human SI<br/>tickets show verse + detected_by + failed_agent<br/>answer / hand-built hamper / approve scaling"}}:::apex
    end
    subgraph CORE["CORE - the 30 verse agents: AD (left) + Dynamic (right) around the Organizer, Cyber as the base"]
        direction LR
        subgraph AD["AD Verse (left) - 10 infrastructure agents"]
            direction TB
            subgraph AD_Claritus20["Claritus 2.0 - state and recovery"]
                direction TB
                a_claritus_core["Claritus Core<br/>live state and health of every verse"]:::ad
                a_memory_allocator["Memory Allocator<br/>caps each conversation's Journe 2.0 at 50 keys"]:::ad
                a_state_reconciler["State Reconciler<br/>checkpoints Journe before each agent and rolls back a crash"]:::ad
                a_rollback_agent["Rollback Agent<br/>rolls back bad deployments and hardens locked-out agents"]:::ad
            end
            subgraph AD_MiniZenith["Mini Zenith - scaling and resources"]
                direction TB
                a_mini_zenith["Mini Zenith<br/>agent-level scaling: a queued agent gets isolated duplicates"]:::ad
                a_cpuv_governor["CPU-V Governor<br/>throttles LLM work above 85% CPU"]:::ad
                a_cache_optimizer["Cache Optimizer<br/>prunes stale and never-hit cache entries"]:::ad
                a_db_sharder["DB Sharder<br/>splits the product catalog into category shards"]:::ad
            end
            subgraph AD_Flourish["Flourish - self-healing"]
                direction TB
                a_flourish["Flourish<br/>restarts dead services and replaces hung sub-organizers"]:::ad
                a_replica_manager["Replica Manager<br/>removes server replicas that stop sending heartbeats"]:::ad
            end
        end
        subgraph PIPE["Organizer pipeline"]
            direction TB
            BUYER(["Buyer / React frontend"]):::user
            ORG["Organizer + sub-organizer pool<br/>router, Organizer LLM, agent locks"]:::core
            SWARM["Fusion swarm - 10 business agents<br/>gifting, ESG, shipping, tax, inventory,<br/>vendor, compliance, cards, CSV, quotation<br/>Journe 2.0 shared memory"]:::core
            CRAG["Per-agent CRAG + global CRAG"]:::core
            LEDGER[("Treewinder ledger<br/>hash-chained blocks of every verse")]:::ledger
            BUYER -->|prompt| ORG -->|runs agents| SWARM --> CRAG -->|every decision| LEDGER
        end
        subgraph DYN["Dynamic Routing Verse (right) - 10 routing, memory and execution agents"]
            direction TB
            subgraph DYN_AurX["AurX - routing intelligence"]
                direction TB
                a_intent_classifier["Intent Classifier<br/>two-tier zero-shot intent: embedding, then LLM JSON"]:::dyn
                a_semantic_router_v2["Semantic Router V2<br/>asks a clarifying question instead of guessing"]:::dyn
                a_fallback_router["Fallback Router<br/>a failing agent hands over to its backup or to Human SI"]:::dyn
                a_time_traveler["Time Traveler<br/>restores an earlier Journe 2.0 version on request"]:::dyn
            end
            subgraph DYN_MemX["MemX - memory intelligence"]
                direction TB
                a_context_compressor["Context Compressor<br/>2-sentence abstractive summary of old history"]:::dyn
                a_state_syncer["State Syncer<br/>binds agent duplicates to the same Journe state"]:::dyn
            end
            subgraph DYN_CerX["CerX - execution intelligence"]
                direction TB
                a_hallucination_checker["Hallucination Checker<br/>NLI + maths check of every claim before global CRAG"]:::dyn
                a_task_prioritizer["Task Prioritizer<br/>multi-task DAG; independent nodes run in parallel"]:::dyn
                a_cross_agent_communicator["Cross-Agent Communicator<br/>lets one agent ask another directly"]:::dyn
                a_result_synthesizer["Result Synthesizer<br/>merges DAG answers into one response"]:::dyn
            end
        end
    end
    subgraph CYBER["Cyber Triangle Verse (base) - 10 security agents"]
        direction LR
        subgraph CYBER_ZTA["ZTA - Zero Trust Access"]
            direction TB
            a_auth["Auth<br/>verifies every caller's identity and role against the path policy"]:::cyber
            a_pii_redactor["PII Redactor<br/>removes personal data from prompts before any agent sees them"]:::cyber
            a_dlp["DLP<br/>scrubs secrets, hashes and leaked system prompts from every answer"]:::cyber
        end
        subgraph CYBER_SASE["SASE - Secure Access Service Edge"]
            direction TB
            a_token_issuer["Token Issuer<br/>signs short-lived grants for every internal agent and tool call"]:::cyber
            a_rate_limit_arbiter["Rate Limit Arbiter<br/>trust score 0-100 sets each user's rate limit"]:::cyber
            a_firewall["Firewall<br/>strikes and time-boxed blocks for users and IPs"]:::cyber
        end
        subgraph CYBER_CSMA["CSMA - Cybersecurity Mesh"]
            direction TB
            a_anomaly_detector["Anomaly Detector<br/>flags and cools down abnormal request bursts"]:::cyber
            a_threat_intel["Threat Intel<br/>matches prompts against a signature feed of known attacks"]:::cyber
            a_sandbox_guardian["Sandbox Guardian<br/>watches the tool sandbox workers and kills runaways"]:::cyber
            a_audit["Audit<br/>writes every security decision to the ledger"]:::cyber
        end
    end
    HSI <-.->|tool lockout / state rollback / zenith scaling| AD
    HSI ==>|overrides, answers, approves| PIPE
    HSI <-.->|hallucination flag / agent crag failed / global crag flag / fallback exhausted| DYN
    AD -->|runs on| CYBER
    PIPE -->|every request passes ingress + egress| CYBER
    DYN -->|runs on| CYBER
    HSI <-.->|compliance review / dlp withheld| CYBER
    classDef apex fill:#fde68a,stroke:#b45309,stroke-width:3px,color:#111
    classDef core fill:#e5e7eb,stroke:#374151,color:#111
    classDef user fill:#ffffff,stroke:#111,color:#111
    classDef ledger fill:#ede9fe,stroke:#6d28d9,color:#111
    classDef cyber fill:#fee2e2,stroke:#b91c1c,color:#111
    classDef ad fill:#dbeafe,stroke:#1d4ed8,color:#111
    classDef dyn fill:#dcfce7,stroke:#15803d,color:#111
    style APEX fill:#fffbeb,stroke:#b45309,stroke-width:3px
    style CORE fill:#f9fafb,stroke:#6b7280
    style PIPE fill:#f3f4f6,stroke:#374151
    style AD fill:#eff6ff,stroke:#1d4ed8
    style DYN fill:#f0fdf4,stroke:#15803d
    style CYBER fill:#fef2f2,stroke:#b91c1c,stroke-width:2px
```

### Booting all 3 verses

`engine.start_verses()` starts the sandbox warm-up, DevOps, Zenith, the Cyber Verse (SandboxGuardian), the AD Verse
loop and the Dynamic Verse (NLI model loads in the background); `engine.stop_verses()` stops them in reverse.
The server's lifespan uses both and prints one more boot line:
`Pyramid Apex: 30/30 verse agents online (Cyber Triangle Verse 10, AD Verse 10, Dynamic Routing Verse 10), Human SI on top`.

`python main.py --check` boots everything without the web server, prints each verse's health and exits 0 when no
agent is critical or stopped (a Dynamic Verse marked "degraded" only means the NLI model isn't installed yet).

## P0 fixes: "stop the bleeding" (enterprise audit)

| # | Problem found in the audit | Fix |
|---|---|---|
| 1 | Journe 2.0 data race: the AD Verse `MemoryAllocator` trimmed a conversation's facts on its own thread while a request was deep-copying them (228 `dictionary changed size during iteration` errors in 3 s) | `MemoryAllocator.tick()` only touches a conversation inside `session_locks.try_hold(session_id)`, the same lock a request holds for its whole run. It never waits: a busy conversation is skipped and trimmed on the next pass (`StateReconciler` already trims inside the request). The cache path, `GET /v1/fusion/memory/{id}` and `POST /v1/dynamic_verse/ask` now read state under the session lock too. |
| 2 | Unbounded memory: 20,000 sessions kept 1,000 histories but 20,000 Journe states, owners, session locks and TimeTraveler copies | `SessionMemory` tracks every conversation in one LRU index (`EDGE_SI_MAX_SESSIONS`, default 1000) plus a TTL (`EDGE_SI_SESSION_TTL`, default 24 h; swept on writes and by the AD Verse). Eviction drops history, Journe state, owner and last agent together, then hooks free the session lock, the TimeTraveler versions and the StateReconciler checkpoint. A conversation a request is using is never evicted. |
| 3 | No request size limit: a 200 MB body reached 1.2 GB of RAM before the 422 | `edge_si/api/body_limit.py`, a pure ASGI middleware mounted outermost: `Content-Length` is checked before the body is read (413 above the limit, 400 if invalid); chunked bodies are counted as they arrive. `/v1/chat` 64 KB, `/v1/csv...` 5 MB, everything else 1 MB. |
| 4 | One admin could push any value of hand-built hamper | Four-eyes rule: a Human SI hamper whose order total is above `EDGE_SI_FOUR_EYES_INR` (₹50,000) goes to `PENDING_APPROVAL` (ledger verdict `PENDING_APPROVAL`, buyer not told). A different admin calls `POST /v1/human_si/confirm` with `approve` (delivered, ledger `HUMAN_OVERRIDE` with `proposed_by` + `approved_by`) or `reject` (back to `OPEN`, ledger `REJECTED`). The proposer and the buyer get 403. Pending proposals survive a restart (rebuilt from the ledger). |

```bash
curl -X POST localhost:8000/v1/human_si/confirm -H "Authorization: Bearer $CFO_TOKEN" \
     -H "Content-Type: application/json" -d '{"ticket_id": "HSI-1a2b3c4d", "decision": "approve", "note": "checked"}'
```

Tests: `tests/test_p0_fixes.py` (15), including a 3-second stress test (4 request threads + the allocator thread, 0 errors) next to a control run of the old unlocked code that reproduces the crash, and a 20,000-session flood that leaves every store at 1,000 entries.

## Run it

```bash
pip install -r requirements.txt
python run_server.py          # boots all 8 parts + the 3 verses, then open http://127.0.0.1:8000/docs
python main.py --check        # boot all 3 verses, print the Pyramid's health, stop
python scripts/e2e_demo.py    # the full story in ~5 seconds
python -m pytest -q tests     # run tests
```

## Endpoints

- `POST /v1/route` `{"prompt": "..."}` returns agent, confidence, source (`kv_cache` / `hybrid` / `escalate`), scores, latency
- `POST /v1/route/correct` fixes a cached route (used by CRAG and Human SI later)
- `GET /v1/cache/stats`, `GET /v1/cache/entries`, `DELETE /v1/cache/entries/{id}`
- `GET /v1/agents`, `POST /v1/agents` register a new agent at runtime
- `GET /health`

## Roadmap

1. Cached vector layer + semantic router (done)
2. Model layer + Organizer LLM + token minimizer (done)
3. Per-agent CRAG + tools (done)
4. Treewinder ledger + global CRAG (done)
5. Security: authn/authz, sandboxes, Antibot agents (done)
6. Tri-traffic: anti-latency manager, secondary cached organizer (done)
7. DevOps / self-fixing agents, CI/CD, VPC hosting bots (done)
8. Human SI edge layer (CEO agent), main.py wiring, end-to-end demo (done)

Pyramid Verse: Fusion swarm + Zenith (done), 1 Cyber Triangle Verse (done), 2 AD Verse (done),
3 Dynamic Routing Verse (done), 4 Pyramid Apex (done).
