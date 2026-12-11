"""Shared test setup. Parts 1-4 test features, so they run with auth off and the sandbox inline;
Part 5 tests switch both on explicitly.

P1 fallback: tests always use SQLite in memory + fakeredis (fast, no services needed), even inside the
docker-compose container where EDGE_SI_DATABASE_URL / EDGE_SI_REDIS_URL point at Postgres and Redis.
Set EDGE_SI_TEST_REAL_BACKENDS=1 to run the suite against the real services instead."""
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


@pytest.fixture(autouse=True)
def _edge_si_test_env(monkeypatch):
    monkeypatch.setenv("EDGE_SI_AUTH_ENABLED", "false")
    monkeypatch.setenv("EDGE_SI_SANDBOX_MODE", "inline")
    monkeypatch.setenv("EDGE_SI_ADMIN_PASSWORD", "AdminPass123")
    monkeypatch.delenv("EDGE_SI_LEDGER_KEY", raising=False)
    monkeypatch.delenv("EDGE_SI_JWT_SECRET", raising=False)
    if os.getenv("EDGE_SI_TEST_REAL_BACKENDS") != "1":
        monkeypatch.delenv("EDGE_SI_DATABASE_URL", raising=False)
        monkeypatch.delenv("EDGE_SI_REDIS_URL", raising=False)
    else:
        _reset_real_backends()


def _reset_real_backends():
    """Real-backend mode: every test starts with empty tables and an empty Redis db."""
    url, rurl = os.getenv("EDGE_SI_DATABASE_URL", ""), os.getenv("EDGE_SI_REDIS_URL", "")
    if url:
        from sqlalchemy import create_engine, text
        from edge_si.storage.models import Base
        eng = create_engine(url)
        Base.metadata.create_all(eng)
        with eng.begin() as c:
            c.execute(text("TRUNCATE request_messages, proposals, gift_requests, "
                           "journe_facts, journe_versions, chat_messages, sessions"))
        eng.dispose()
    if rurl:
        import redis
        redis.Redis.from_url(rurl).flushdb()
