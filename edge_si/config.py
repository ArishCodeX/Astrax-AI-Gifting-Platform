"""
Edge SI Architecture - global configuration.

Every tunable of the system lives here so later parts (Organizer, CRAG,
Treewinder, Antibot, Tri-traffic, Human SI) can share one source of truth.
Values can be overridden with environment variables prefixed EDGE_SI_.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _env(name: str, default):
    raw = os.getenv(f"EDGE_SI_{name}")
    if raw is None:
        return default
    if isinstance(default, bool):
        return raw.lower() in {"1", "true", "yes", "on"}
    return type(default)(raw)


BASE_DIR = Path(__file__).resolve().parent.parent


@dataclass
class EdgeSIConfig:
    # ---- Embedding layer ("embedded into vectors of tokens") ----
    # "hashing" = fast, offline, zero-download embedder (default for hackathon demo)
    # "sentence-transformers" = real neural embeddings if the package is installed
    embedder_backend: str = field(default_factory=lambda: _env("EMBEDDER", "hashing"))
    embedding_dim: int = field(default_factory=lambda: _env("EMBEDDING_DIM", 512))
    st_model_name: str = field(default_factory=lambda: _env("ST_MODEL", "all-MiniLM-L6-v2"))

    # ---- Cached vector layer ----
    data_dir: Path = field(default_factory=lambda: Path(_env("DATA_DIR", str(BASE_DIR / "edge_si_data"))))
    cache_max_entries: int = field(default_factory=lambda: _env("CACHE_MAX", 5000))
    cache_ttl_seconds: int = field(default_factory=lambda: _env("CACHE_TTL", 7 * 24 * 3600))
    persist_cache: bool = field(default_factory=lambda: _env("PERSIST_CACHE", True))

    # ---- Semantic KV-style route cache ----
    # A previous prompt with cosine similarity >= this value reuses its cached agent route.
    route_cache_threshold: float = field(default_factory=lambda: _env("ROUTE_CACHE_THRESHOLD", 0.86))
    # Cross-link two cached prompts if they are at least this similar.
    cross_link_threshold: float = field(default_factory=lambda: _env("CROSS_LINK_THRESHOLD", 0.70))

    # ---- Hybrid semantic matching (fallback when cache misses) ----
    hybrid_semantic_weight: float = field(default_factory=lambda: _env("W_SEMANTIC", 0.6))
    hybrid_lexical_weight: float = field(default_factory=lambda: _env("W_LEXICAL", 0.3))
    hybrid_prior_weight: float = field(default_factory=lambda: _env("W_PRIOR", 0.1))
    # Below this hybrid score the router escalates to the Organizer LLM (Part 2).
    min_route_confidence: float = field(default_factory=lambda: _env("MIN_ROUTE_CONFIDENCE", 0.18))

    # ---- Model layer (Part 2) ----
    # ollama (default, offline) | openai | gemini | mock
    llm_provider: str = field(default_factory=lambda: _env("LLM_PROVIDER", "ollama"))
    # If the primary model is down, fall back to the offline mock so the demo never crashes.
    llm_fallback_to_mock: bool = field(default_factory=lambda: _env("LLM_FALLBACK_TO_MOCK", True))
    llm_temperature: float = field(default_factory=lambda: _env("LLM_TEMPERATURE", 0.2))
    llm_max_tokens: int = field(default_factory=lambda: _env("LLM_MAX_TOKENS", 512))
    llm_timeout: float = field(default_factory=lambda: _env("LLM_TIMEOUT", 120.0))
    ollama_host: str = field(default_factory=lambda: _env("OLLAMA_HOST", "http://localhost:11434"))
    ollama_model: str = field(default_factory=lambda: _env("OLLAMA_MODEL", "llama3"))  # or qwen2.5
    ollama_num_ctx: int = field(default_factory=lambda: _env("OLLAMA_NUM_CTX", 4096))
    openai_model: str = field(default_factory=lambda: _env("OPENAI_MODEL", "gpt-4o"))
    openai_base_url: str = field(default_factory=lambda: _env("OPENAI_BASE_URL", "https://api.openai.com/v1"))
    gemini_model: str = field(default_factory=lambda: _env("GEMINI_MODEL", "gemini-3.8-flash"))

    # ---- Token minimizer (Part 2) ----
    context_token_budget: int = field(default_factory=lambda: _env("CONTEXT_TOKEN_BUDGET", 1200))
    keep_last_turns: int = field(default_factory=lambda: _env("KEEP_LAST_TURNS", 2))
    history_relevance_threshold: float = field(default_factory=lambda: _env("HISTORY_RELEVANCE", 0.12))
    max_message_tokens: int = field(default_factory=lambda: _env("MAX_MESSAGE_TOKENS", 300))

    # ---- Organizer (Part 2) ----
    # Router decisions at or above this confidence skip the Organizer LLM call entirely (token saving).
    organizer_fast_path_confidence: float = field(default_factory=lambda: _env("ORGANIZER_FAST_PATH", 0.45))
    organizer_top_k_agents: int = field(default_factory=lambda: _env("ORGANIZER_TOP_K", 3))

    # ---- Treewinder (Part 4) ----
    # Secret for HMAC-signed ledger blocks: set EDGE_SI_LEDGER_KEY (read directly by the Ledger).
    treewinder_window: int = field(default_factory=lambda: _env("TREEWINDER_WINDOW", 50))
    treewinder_degraded_below: float = field(default_factory=lambda: _env("TREEWINDER_DEGRADED_BELOW", 0.5))

    # ---- Security (Part 5) ----
    auth_enabled: bool = field(default_factory=lambda: _env("AUTH_ENABLED", True))
    jwt_ttl_minutes: int = field(default_factory=lambda: _env("JWT_TTL_MINUTES", 120))
    allow_buyer_signup: bool = field(default_factory=lambda: _env("ALLOW_BUYER_SIGNUP", True))
    rate_limit_per_minute: int = field(default_factory=lambda: _env("RATE_LIMIT_PER_MINUTE", 30))
    antibot_block_threshold: float = field(default_factory=lambda: _env("ANTIBOT_BLOCK", 0.6))
    antibot_flag_threshold: float = field(default_factory=lambda: _env("ANTIBOT_FLAG", 0.3))
    # "process" = tools run in an isolated worker process; "inline" = same process (tests)
    sandbox_mode: str = field(default_factory=lambda: _env("SANDBOX_MODE", "process"))
    sandbox_timeout_s: float = field(default_factory=lambda: _env("SANDBOX_TIMEOUT", 15.0))
    sandbox_memory_mb: int = field(default_factory=lambda: _env("SANDBOX_MEMORY_MB", 2048))

    # ---- Tri-traffic / anti-latency (Part 6) ----
    # Global safety cap on model calls. The per-agent locks already allow at most one call per agent,
    # so this only needs to cover "number of agents + Organizer".
    llm_max_concurrency: int = field(default_factory=lambda: _env("LLM_MAX_CONCURRENCY", 5))
    llm_queue_timeout_s: float = field(default_factory=lambda: _env("LLM_QUEUE_TIMEOUT", 60.0))
    # Parallel sub-organizers. The traffic gate's standard lane admits exactly this many requests at once.
    organizer_pool_size: int = field(default_factory=lambda: _env("ORGANIZER_POOL_SIZE", 5))
    agent_locks_enabled: bool = field(default_factory=lambda: _env("AGENT_LOCKS", True))
    agent_lock_timeout_s: float = field(default_factory=lambda: _env("AGENT_LOCK_TIMEOUT", 120.0))
    gate_slow_queue_max: int = field(default_factory=lambda: _env("GATE_SLOW_QUEUE_MAX", 32))
    gate_slow_wait_s: float = field(default_factory=lambda: _env("GATE_SLOW_WAIT", 30.0))
    response_cache_threshold: float = field(default_factory=lambda: _env("RESPONSE_CACHE_THRESHOLD", 0.92))
    response_cache_ttl_s: float = field(default_factory=lambda: _env("RESPONSE_CACHE_TTL", 600.0))

    # ---- DevOps self-fixing (Part 7) ----
    devops_enabled: bool = field(default_factory=lambda: _env("DEVOPS_ENABLED", True))
    devops_interval_s: float = field(default_factory=lambda: _env("DEVOPS_INTERVAL", 30.0))
    devops_threshold: float = field(default_factory=lambda: _env("DEVOPS_THRESHOLD", 0.5))
    devops_recover_threshold: float = field(default_factory=lambda: _env("DEVOPS_RECOVER_THRESHOLD", 0.8))
    devops_min_samples: int = field(default_factory=lambda: _env("DEVOPS_MIN_SAMPLES", 5))
    devops_lockout_s: float = field(default_factory=lambda: _env("DEVOPS_LOCKOUT", 600.0))
    devops_circuit_breaker: bool = field(default_factory=lambda: _env("DEVOPS_CIRCUIT_BREAKER", True))

    # ---- Pyramid Verse Part 1: Cyber Triangle Verse (10-agent security mesh) ----
    cyber_enabled: bool = field(default_factory=lambda: _env("CYBER_ENABLED", True))
    internal_tokens_enforced: bool = field(default_factory=lambda: _env("INTERNAL_TOKENS", True))
    internal_grant_ttl_s: float = field(default_factory=lambda: _env("INTERNAL_GRANT_TTL", 300.0))
    internal_tool_ttl_s: float = field(default_factory=lambda: _env("INTERNAL_TOOL_TTL", 10.0))
    trust_baseline: float = field(default_factory=lambda: _env("TRUST_BASELINE", 70.0))
    firewall_strikes: int = field(default_factory=lambda: _env("FIREWALL_STRIKES", 5))
    firewall_window_s: float = field(default_factory=lambda: _env("FIREWALL_WINDOW", 600.0))
    firewall_block_s: float = field(default_factory=lambda: _env("FIREWALL_BLOCK", 900.0))
    anomaly_window_s: float = field(default_factory=lambda: _env("ANOMALY_WINDOW", 60.0))
    anomaly_flag_requests: int = field(default_factory=lambda: _env("ANOMALY_FLAG_REQUESTS", 5))
    anomaly_block_requests: int = field(default_factory=lambda: _env("ANOMALY_BLOCK_REQUESTS", 8))
    guardian_cpu_pct: float = field(default_factory=lambda: _env("GUARDIAN_CPU_PCT", 90.0))

    # ---- Pyramid Verse Part 2: AD Verse (Claritus 2.0, Mini Zenith, Flourish) ----
    ad_enabled: bool = field(default_factory=lambda: _env("AD_ENABLED", True))
    ad_interval_s: float = field(default_factory=lambda: _env("AD_INTERVAL", 5.0))
    mini_zenith_wait_ms: float = field(default_factory=lambda: _env("MINI_ZENITH_WAIT_MS", 500.0))
    mini_zenith_max_dups: int = field(default_factory=lambda: _env("MINI_ZENITH_MAX_DUPS", 2))
    mini_zenith_idle_s: float = field(default_factory=lambda: _env("MINI_ZENITH_IDLE", 120.0))
    journe_max_keys: int = field(default_factory=lambda: _env("JOURNE_MAX_KEYS", 50))
    cpu_throttle_pct: float = field(default_factory=lambda: _env("CPU_THROTTLE_PCT", 85.0))
    cpu_restore_pct: float = field(default_factory=lambda: _env("CPU_RESTORE_PCT", 70.0))
    cache_max_age_s: float = field(default_factory=lambda: _env("CACHE_MAX_AGE", 3600.0))
    cache_zero_hit_grace_s: float = field(default_factory=lambda: _env("CACHE_ZERO_HIT_GRACE", 600.0))
    cache_prune_interval_s: float = field(default_factory=lambda: _env("CACHE_PRUNE_INTERVAL", 300.0))
    db_shards: int = field(default_factory=lambda: _env("DB_SHARDS", 10))
    replica_heartbeat_timeout_s: float = field(default_factory=lambda: _env("REPLICA_TIMEOUT", 15.0))
    flourish_hung_s: float = field(default_factory=lambda: _env("FLOURISH_HUNG", 300.0))

    # ---- Pyramid Verse Part 3: Dynamic Routing Verse (AurX, MemX, CerX) ----
    dynamic_enabled: bool = field(default_factory=lambda: _env("DYNAMIC_ENABLED", True))
    fallback_threshold: int = field(default_factory=lambda: _env("FALLBACK_THRESHOLD", 3))
    fallback_probe_s: float = field(default_factory=lambda: _env("FALLBACK_PROBE", 60.0))
    clarify_margin: float = field(default_factory=lambda: _env("CLARIFY_MARGIN", 0.03))
    clarify_max_confidence: float = field(default_factory=lambda: _env("CLARIFY_MAX_CONFIDENCE", 0.35))
    time_travel_versions: int = field(default_factory=lambda: _env("TIME_TRAVEL_VERSIONS", 20))
    compress_history: bool = field(default_factory=lambda: _env("COMPRESS_HISTORY", True))
    intent_route_threshold: float = field(default_factory=lambda: _env("INTENT_ROUTE_THRESHOLD", 0.75))
    intent_llm_threshold: float = field(default_factory=lambda: _env("INTENT_LLM_THRESHOLD", 0.5))
    dag_max_parallel: int = field(default_factory=lambda: _env("DAG_MAX_PARALLEL", 4))
    nli_enabled: bool = field(default_factory=lambda: _env("NLI_ENABLED", True))
    nli_model: str = field(default_factory=lambda: _env("NLI_MODEL", "cross-encoder/nli-MiniLM2-L6-H768"))

    # ---- P0 hardening (enterprise audit) ----
    max_sessions: int = field(default_factory=lambda: _env("MAX_SESSIONS", 1000))           # LRU cap
    session_ttl_s: float = field(default_factory=lambda: _env("SESSION_TTL", 24 * 3600.0))  # idle -> freed
    max_body_chat: int = field(default_factory=lambda: _env("MAX_BODY_CHAT", 64 * 1024))     # /v1/chat, bytes
    max_body_upload: int = field(default_factory=lambda: _env("MAX_BODY_UPLOAD", 5 * 1024 * 1024))  # /v1/csv
    max_body_default: int = field(default_factory=lambda: _env("MAX_BODY_DEFAULT", 1024 * 1024))    # all else
    four_eyes_threshold_inr: float = field(default_factory=lambda: _env("FOUR_EYES_INR", 50_000.0))
    # ---- P1: distributed state. Empty DATABASE_URL = a SQLite file at <data_dir>/app.db (survives restarts),
    # or SQLite in memory when DB_FILE_DEFAULT=false / persist_cache is off (the test suite); fakeredis / in-process
    database_url: str = field(default_factory=lambda: _env("DATABASE_URL", ""))    # postgresql+psycopg://...
    db_file_default: bool = field(default_factory=lambda: _env("DB_FILE_DEFAULT", True))
    redis_url: str = field(default_factory=lambda: _env("REDIS_URL", ""))          # redis://redis:6379/0
    redis_prefix: str = field(default_factory=lambda: _env("REDIS_PREFIX", "edge_si"))
    lock_lease_s: float = field(default_factory=lambda: _env("LOCK_LEASE", 60.0))   # Redis lock TTL, renewed while held
    dag_pool_workers: int = field(default_factory=lambda: _env("DAG_POOL_WORKERS", 10))  # ONE shared DAG pool

    # ---- Pyramid Verse: Zenith auto-scaler (the "heat" mechanic) ----
    zenith_enabled: bool = field(default_factory=lambda: _env("ZENITH_ENABLED", True))
    zenith_interval_s: float = field(default_factory=lambda: _env("ZENITH_INTERVAL", 5.0))
    zenith_max_pool: int = field(default_factory=lambda: _env("ZENITH_MAX_POOL", 10))
    zenith_auto_max: int = field(default_factory=lambda: _env("ZENITH_AUTO_MAX", 8))      # above this: CEO approval
    zenith_step: int = field(default_factory=lambda: _env("ZENITH_STEP", 1))
    zenith_heat_ratio: float = field(default_factory=lambda: _env("ZENITH_HEAT_RATIO", 0.75))
    zenith_calm_ratio: float = field(default_factory=lambda: _env("ZENITH_CALM_RATIO", 0.5))
    zenith_cooldown_s: float = field(default_factory=lambda: _env("ZENITH_COOLDOWN", 60.0))
    zenith_max_replicas: int = field(default_factory=lambda: _env("ZENITH_MAX_REPLICAS", 2))
    zenith_approval_ttl_s: float = field(default_factory=lambda: _env("ZENITH_APPROVAL_TTL", 900.0))

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)

    def effective_database_url(self) -> str:
        """The database everything relational uses: DATABASE_URL, else a SQLite file in data_dir so
        conversations and gifting requests survive a restart, else "" (SQLite in memory)."""
        if self.database_url:
            return self.database_url
        if self.persist_cache and self.db_file_default:
            return f"sqlite:///{(self.data_dir / 'app.db').resolve().as_posix()}"
        return ""


settings = EdgeSIConfig()
