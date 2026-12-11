# Edge SI Architecture

```mermaid
flowchart TD
    %% ================= 1. CLIENT LAYER =================
    subgraph L1["1 - Client Layer"]
        direction TB
        UI["React Frontend<br/>Buyer portal + CEO console"]
        AUTH["JWT Auth<br/>HS256 tokens, admin / buyer roles<br/>PBKDF2 passwords, login lockout"]
        RL["Rate Limiter<br/>per-user sliding window"]
        subgraph GATE["Traffic Gate - Tri-Traffic"]
            direction LR
            FAST["FAST lane<br/>Secondary cached organizer<br/>verified answers, no LLM"]
            STD["STANDARD lane<br/>free pool slot"]
            SLOW["SLOW lane<br/>FIFO overflow queue"]
            SHED["SHED<br/>503 + Retry-After"]
        end
    end

    %% ================= 2. SECURITY LAYER =================
    subgraph L2["2 - Security Layer"]
        direction TB
        AB["Antibot<br/>Prompt-injection scanner<br/>regex signatures + semantic attack match"]
        BLOCK["Blocked request<br/>403 + security event"]
    end

    %% ================= 3. ORCHESTRATION LAYER =================
    subgraph L3["3 - Orchestration Layer"]
        direction TB
        subgraph POOL["Sub-Organizer Pool"]
            direction LR
            SO1["Sub-Org 1"]
            SO2["Sub-Org 2"]
            SO3["Sub-Org 3"]
            SO4["Sub-Org 4"]
            SO5["Sub-Org 5"]
        end
        ROUTER["Semantic KV Router<br/>hybrid match: vectors + BM25 + prior"]
        VC[("Vector Cache<br/>cross-linked embeddings<br/>TTL + LRU eviction")]
        ORG["Organizer LLM<br/>Ollama llama3 / qwen2.5<br/>swappable: OpenAI, Gemini"]
        TM["Token Minimizer<br/>drops irrelevant history<br/>fits the context budget"]
    end

    %% ================= 4. AGENT & EXECUTION LAYER =================
    subgraph L4["4 - Agent and Execution Layer"]
        direction TB
        LOCKS["Per-Agent Mutex Locks<br/>same agent queues, different agents run in parallel"]
        subgraph AGENTS["Sub-Agents"]
            direction LR
            GIFT["Gifting Agent"]
            ESG["ESG Agent"]
            CSV["CSV / Greeting Agent"]
            QUOTE["Quotation Agent"]
        end
        CRAG["Per-Agent CRAG Loop<br/>grade: budget, eco tag, stock<br/>corrective re-prompt"]
        subgraph SANDBOX["Tool Sandbox - isolated process"]
            direction LR
            ORT["OR-Tools CP-SAT<br/>hamper knapsack"]
            ESGT["ESG Calculator<br/>CO2e + plastic saved"]
        end
    end

    %% ================= 5. AUDIT & GOVERNANCE LAYER =================
    subgraph L5["5 - Audit and Governance Layer"]
        direction TB
        GCRAG["Global CRAG<br/>grounded numbers, PII redaction<br/>flag for human review"]
        LEDGER[("Treewinder Ledger<br/>SHA-256 hash chain<br/>optional HMAC signing")]
        DEVOPS["DevOps Agent - Self-Fixing<br/>L1 prompt hardening, L2 safe mode<br/>L3 tool lockout, circuit breaker"]
        HSI["Human SI - CEO Queue<br/>manual hamper / answer<br/>human override"]
    end

    %% ================= MAIN REQUEST FLOW =================
    UI -->|"login"| AUTH
    AUTH -->|"Bearer JWT"| RL
    RL --> FAST
    FAST -->|"cache miss"| STD
    STD -.->|"pool busy"| SLOW
    SLOW -.->|"queue full"| SHED
    FAST ==>|"instant answer"| UI

    STD --> AB
    SLOW --> AB
    AB -->|"malicious"| BLOCK
    AB ==>|"clean prompt"| POOL

    POOL ==> ROUTER
    ROUTER <-->|"lookup / store route"| VC
    ROUTER -->|"low confidence"| ORG
    TM --> ORG
    ROUTER ==>|"fast path"| LOCKS
    ORG ==>|"chosen agent + task"| LOCKS

    LOCKS ==> AGENTS
    AGENTS ==> CRAG
    CRAG -->|"tool call"| SANDBOX
    SANDBOX -->|"tool result"| CRAG
    CRAG -.->|"FAIL: correct and retry"| AGENTS

    CRAG ==> GCRAG
    GCRAG -->|"verified answer"| UI
    GCRAG -->|"needs_human"| HSI
    HSI -->|"human answer"| UI

    %% ================= AUDIT TRAIL =================
    BLOCK -.->|"security block"| LEDGER
    CRAG -.->|"crag block"| LEDGER
    GCRAG -.->|"global_crag block"| LEDGER
    HSI -.->|"human_si block"| LEDGER
    LEDGER -->|"agent health"| DEVOPS
    DEVOPS -.->|"devops block"| LEDGER
    DEVOPS -->|"patch prompt / safe mode / lockout"| AGENTS

    %% ================= STYLES =================
    classDef client fill:#E3F2FD,stroke:#1565C0,stroke-width:2px,color:#0D47A1
    classDef lane fill:#BBDEFB,stroke:#1565C0,color:#0D47A1
    classDef shed fill:#FFCDD2,stroke:#C62828,color:#B71C1C
    classDef security fill:#FFEBEE,stroke:#C62828,stroke-width:3px,color:#B71C1C
    classDef orch fill:#EDE7F6,stroke:#5E35B1,stroke-width:2px,color:#311B92
    classDef agent fill:#E8F5E9,stroke:#2E7D32,stroke-width:2px,color:#1B5E20
    classDef sandbox fill:#FFF8E1,stroke:#F9A825,stroke-width:2px,color:#E65100
    classDef ledger fill:#FFF3E0,stroke:#E65100,stroke-width:4px,color:#BF360C
    classDef gov fill:#ECEFF1,stroke:#37474F,stroke-width:2px,color:#263238
    classDef human fill:#FCE4EC,stroke:#AD1457,stroke-width:3px,color:#880E4F

    class UI,AUTH,RL client
    class FAST,STD,SLOW lane
    class SHED,BLOCK shed
    class AB security
    class SO1,SO2,SO3,SO4,SO5,ROUTER,VC,ORG,TM orch
    class LOCKS,GIFT,ESG,CSV,QUOTE,CRAG agent
    class ORT,ESGT sandbox
    class LEDGER ledger
    class GCRAG,DEVOPS gov
    class HSI human

    style L1 fill:#F5FAFF,stroke:#1565C0,stroke-width:2px
    style L2 fill:#FFF5F5,stroke:#C62828,stroke-width:3px,stroke-dasharray:6 3
    style L3 fill:#F8F5FF,stroke:#5E35B1,stroke-width:2px
    style L4 fill:#F4FBF4,stroke:#2E7D32,stroke-width:2px
    style L5 fill:#FFFAF2,stroke:#E65100,stroke-width:3px
    style GATE fill:#E8F1FB,stroke:#1565C0
    style POOL fill:#F1ECFA,stroke:#5E35B1
    style AGENTS fill:#EAF6EA,stroke:#2E7D32
    style SANDBOX fill:#FFFDE7,stroke:#F9A825,stroke-dasharray:4 2
```

**Legend**
- Thick arrows (`==>`): the main request path
- Dotted arrows (`-.->`): ledger writes, retries and overflow
- Blue: client layer and traffic lanes
- Red: security and rejection
- Purple: orchestration
- Green: agents and CRAG
- Yellow: sandboxed tools
- Orange, heavy border: Treewinder ledger
- Pink: Human SI (CEO)
