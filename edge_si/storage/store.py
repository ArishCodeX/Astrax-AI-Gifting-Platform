"""
Database access for conversation state (P1 Phase 1).

    db = Database("postgresql+psycopg://edge:edge@postgres:5432/edge_si")   # production
    db = Database("")                                                       # tests: SQLite in memory
    store = SessionStore(db)

Every method is one short transaction. Statements are SQLAlchemy Core (fast) on the ORM models in
models.py. Upserts use ON CONFLICT on both PostgreSQL and SQLite, so two workers creating the same
conversation at the same moment never collide.

SQLite in memory is one shared connection (StaticPool), so its transactions are serialised with a lock;
PostgreSQL uses a normal connection pool and needs no process lock (the Redis session lock already
gives one writer per conversation across all workers).
"""
from __future__ import annotations

import dataclasses
import json
import threading
import time
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Tuple

from sqlalchemy import bindparam, create_engine, delete, event, func, select, update
from sqlalchemy.engine import make_url
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.orm import Session as OrmSession, sessionmaker
from sqlalchemy.pool import StaticPool

from .models import Base, ChatMessage, JourneFact, JourneVersion, Session

SQLITE_MEMORY = "sqlite+pysqlite:///:memory:"


def _default(o: Any) -> Any:
    if dataclasses.is_dataclass(o) and not isinstance(o, type):
        return dataclasses.asdict(o)
    if isinstance(o, (set, frozenset, tuple)):
        return list(o)
    for attr in ("item", "tolist"):          # numpy scalars / arrays
        fn = getattr(o, attr, None)
        if callable(fn):
            try:
                return fn()
            except Exception:  # pragma: no cover
                break
    return str(o)


def dumps(v: Any) -> str:
    return json.dumps(v, default=_default, ensure_ascii=False, separators=(",", ":"))


def digest(state: Any) -> str:
    """Stable hash of a whole state dict (decides whether a commit needs a new version)."""
    import hashlib
    return hashlib.sha1(json.dumps(state, default=_default, sort_keys=True, separators=(",", ":"))
                        .encode()).hexdigest()


def loads(s: str) -> Any:
    return json.loads(s)


# ---------------------------------------------------------------- state <-> rows
STACK_KEY = "$stack"
STATE_PREFIX = "$state:"
BOARD_PREFIX = "$board:"


def state_to_rows(state: Dict[str, Any]) -> List[Dict[str, Any]]:
    """A state dict -> journe_facts rows (lossless for JSON-able values)."""
    rows: List[Dict[str, Any]] = []
    board = state.get("journe")
    if isinstance(board, dict):
        for k, f in (board.get("facts") or {}).items():
            f = f if isinstance(f, dict) else {"value": f}
            rows.append({"key": k, "value_json": dumps(f.get("value")), "agent_id": str(f.get("by") or "-")[:64],
                         "fact_ts": f.get("ts"), "is_meta": False})
        rows.append({"key": STACK_KEY, "value_json": dumps(board.get("stack", [])), "agent_id": "-",
                     "fact_ts": None, "is_meta": True})
        for k, v in board.items():
            if k not in ("facts", "stack"):
                rows.append({"key": BOARD_PREFIX + k, "value_json": dumps(v), "agent_id": "-", "fact_ts": None,
                             "is_meta": True})
    for k, v in state.items():
        if k != "journe":
            rows.append({"key": STATE_PREFIX + k, "value_json": dumps(v), "agent_id": "-", "fact_ts": None,
                         "is_meta": True})
    return rows


def rows_to_state(rows: Iterable[Tuple[str, str, str, Optional[float], bool]]) -> Dict[str, Any]:
    state: Dict[str, Any] = {}
    board: Optional[Dict[str, Any]] = None
    for key, value_json, agent_id, fact_ts, is_meta in rows:
        if is_meta and key.startswith(STATE_PREFIX):
            state[key[len(STATE_PREFIX):]] = loads(value_json)
            continue
        if board is None:
            board = {"facts": {}, "stack": []}
        if key == STACK_KEY:
            board["stack"] = loads(value_json)
        elif is_meta and key.startswith(BOARD_PREFIX):
            board[key[len(BOARD_PREFIX):]] = loads(value_json)
        else:
            board["facts"][key] = {"value": loads(value_json), "by": agent_id, "ts": fact_ts}
    if board is not None:
        state["journe"] = board
    return state


# ---------------------------------------------------------------- database
def _ensure_sqlite_dir(url: str) -> None:
    path = make_url(url).database
    if path:
        Path(path).parent.mkdir(parents=True, exist_ok=True)


def _sqlite_file_pragmas(dbapi_conn, _record) -> None:
    """A SQLite FILE: WAL lets readers run during a write, busy_timeout waits instead of 'database is locked'."""
    cur = dbapi_conn.cursor()
    cur.execute("PRAGMA journal_mode=WAL")
    cur.execute("PRAGMA busy_timeout=5000")
    cur.execute("PRAGMA synchronous=NORMAL")
    cur.close()


class Database:
    def __init__(self, url: str = ""):
        self.url = url or SQLITE_MEMORY
        self.is_sqlite = self.url.startswith("sqlite")
        if self.is_sqlite:
            kw: Dict[str, Any] = {"connect_args": {"check_same_thread": False}}
            in_memory = ":memory:" in self.url or self.url.rstrip("/") in ("sqlite:", "sqlite+pysqlite:")
            if in_memory:
                kw["poolclass"] = StaticPool        # one shared in-memory database for every thread
            else:
                _ensure_sqlite_dir(self.url)
            self.engine = create_engine(self.url, **kw)
            if not in_memory:
                event.listen(self.engine, "connect", _sqlite_file_pragmas)
        else:
            self.engine = create_engine(self.url, pool_pre_ping=True, pool_size=10, max_overflow=20)
        self._serial = threading.RLock() if self.is_sqlite else None
        Base.metadata.create_all(self.engine)
        # ORM sessions for the business layer; expire_on_commit=False so rows stay readable after commit
        self._orm = sessionmaker(bind=self.engine, expire_on_commit=False, future=True)

    @property
    def dialect(self) -> str:
        return self.engine.dialect.name

    @contextmanager
    def tx(self) -> Iterator[Any]:
        with (self._serial if self._serial is not None else nullcontext()):
            with self.engine.begin() as conn:
                yield conn

    @contextmanager
    def orm(self) -> Iterator[OrmSession]:
        """One ORM unit of work: commit on success, roll back on any exception, always close.
        SQLite shares one connection (or one file), so its units of work are serialised like tx()."""
        with (self._serial if self._serial is not None else nullcontext()):
            session = self._orm()
            try:
                yield session
                session.commit()
            except BaseException:
                session.rollback()
                raise
            finally:
                session.close()

    def insert(self, model):
        """INSERT that supports ON CONFLICT on PostgreSQL and SQLite."""
        return (postgresql.insert if self.dialect == "postgresql" else sqlite.insert)(model)

    def describe(self) -> str:
        return "sqlite (in memory)" if self.url == SQLITE_MEMORY else self.engine.url.render_as_string(hide_password=True)

    def dispose(self) -> None:
        self.engine.dispose()


class SessionStore:
    def __init__(self, db: Database, max_messages: int = 50):
        self.db = db
        self.max_messages = max_messages
        b = bindparam
        # hot-path statements are built ONCE (SQLAlchemy then only binds parameters per call)
        self._q_ensure = self.db.insert(Session).values(id=b("sid"), created_at=b("now"), last_seen=b("now")) \
            .on_conflict_do_nothing(index_elements=[Session.id])
        self._q_seen = update(Session).where(Session.id == b("sid")).values(last_seen=b("now"))
        self._q_seen_msg = update(Session).where(Session.id == b("sid")).values(last_seen=b("now"),
                                                                               last_message_at=b("now"))
        self._q_agent = update(Session).where(Session.id == b("sid")).values(last_seen=b("now"),
                                                                             last_agent=b("agent"))
        self._q_claim = update(Session).where(Session.id == b("sid"), Session.owner.is_(None)).values(owner=b("owner"))
        self._q_owner = select(Session.owner).where(Session.id == b("sid"))
        self._q_last_agent = select(Session.last_agent).where(Session.id == b("sid"))
        self._q_exists = select(Session.id).where(Session.id == b("sid"))
        self._q_count = select(func.count()).select_from(Session)
        self._q_msg = self.db.insert(ChatMessage).values(session_id=b("sid"), role=b("role"), content=b("content"),
                                                         created_at=b("now"))
        self._q_hist = (select(ChatMessage.role, ChatMessage.content).where(ChatMessage.session_id == b("sid"))
                        .order_by(ChatMessage.id.desc()).limit(max_messages))
        self._q_has_hist = select(ChatMessage.id).where(ChatMessage.session_id == b("sid")).limit(1)
        self._q_latest = (select(JourneVersion.version_number, JourneVersion.digest)
                          .where(JourneVersion.session_id == b("sid"))
                          .order_by(JourneVersion.version_number.desc()).limit(1))
        self._q_facts = (select(JourneFact.key, JourneFact.value_json, JourneFact.agent_id, JourneFact.fact_ts,
                                JourneFact.is_meta)
                         .where(JourneFact.session_id == b("sid"), JourneFact.version_number == b("v"))
                         .order_by(JourneFact.id))
        self._q_last_fp = (select(JourneVersion.fingerprint)
                           .where(JourneVersion.session_id == b("sid"), JourneVersion.travel_number.is_not(None))
                           .order_by(JourneVersion.travel_number.desc()).limit(1))
        ids = bindparam("ids", expanding=True)
        self._q_del = [delete(JourneFact).where(JourneFact.session_id.in_(ids)),
                       delete(JourneVersion).where(JourneVersion.session_id.in_(ids)),
                       delete(ChatMessage).where(ChatMessage.session_id.in_(ids)),
                       delete(Session).where(Session.id.in_(ids))]
        self._q_oldest = select(Session.id).order_by(Session.last_seen, Session.created_at).limit(b("n"))
        self._q_ins_version = self.db.insert(JourneVersion)
        self._q_ins_facts = self.db.insert(JourneFact)
        self._q_prune = select(JourneVersion.version_number).where(
            JourneVersion.session_id == b("sid"), JourneVersion.version_number != b("v"),
            JourneVersion.travel_number.is_(None) | (JourneVersion.travel_number <= b("tmin")))
        vs = bindparam("vs", expanding=True)
        self._q_prune_del = [delete(JourneFact).where(JourneFact.session_id == b("sid"), JourneFact.version_number.in_(vs)),
                             delete(JourneVersion).where(JourneVersion.session_id == b("sid"),
                                                         JourneVersion.version_number.in_(vs))]
        self._q_maxes = select(func.max(JourneVersion.version_number), func.max(JourneVersion.travel_number)) \
            .where(JourneVersion.session_id == b("sid"))

    # ------------------------------------------------------------ sessions
    def _ensure(self, conn, sid: str, now: float) -> bool:
        """Create the conversation row if it is new. Returns True if this call created it."""
        return (conn.execute(self._q_ensure, {"sid": sid, "now": now}).rowcount or 0) > 0

    def touch(self, sid: str, now: float) -> bool:
        with self.db.tx() as c:
            created = self._ensure(c, sid, now)
            if not created:
                c.execute(self._q_seen, {"sid": sid, "now": now})
            return created

    def exists(self, sid: str) -> bool:
        with self.db.tx() as c:
            return c.execute(self._q_exists, {"sid": sid}).first() is not None

    def count(self) -> int:
        with self.db.tx() as c:
            return int(c.execute(self._q_count).scalar_one())

    def oldest(self, limit: int) -> List[str]:
        with self.db.tx() as c:
            return [r[0] for r in c.execute(self._q_oldest, {"n": limit})]

    def idle_since(self, before: float, limit: int = 1000) -> List[str]:
        with self.db.tx() as c:
            q = (select(Session.id).where(Session.last_seen <= before)
                 .order_by(Session.last_seen, Session.created_at).limit(limit))
            return [r[0] for r in c.execute(q)]

    def session_ids(self) -> List[str]:
        with self.db.tx() as c:
            return [r[0] for r in c.execute(select(Session.id).order_by(Session.last_seen, Session.created_at))]

    def delete(self, ids: List[str]) -> int:
        """Everything a conversation holds, in one transaction (works with or without FK cascades)."""
        if not ids:
            return 0
        with self.db.tx() as c:
            n = 0
            for q in self._q_del:
                n = c.execute(q, {"ids": list(ids)}).rowcount or 0
            return n

    def claim(self, sid: str, owner: str, now: float) -> Tuple[str, bool]:
        """Atomic first-writer-wins ownership. Returns (owner after the call, created)."""
        with self.db.tx() as c:
            created = self._ensure(c, sid, now)
            if not created:
                c.execute(self._q_seen, {"sid": sid, "now": now})
            c.execute(self._q_claim, {"sid": sid, "owner": owner})
            return c.execute(self._q_owner, {"sid": sid}).scalar_one(), created

    def owner(self, sid: str) -> Optional[str]:
        with self.db.tx() as c:
            return c.execute(self._q_owner, {"sid": sid}).scalar_one_or_none()

    def set_last_agent(self, sid: str, agent_id: str, now: float) -> bool:
        with self.db.tx() as c:
            created = self._ensure(c, sid, now)
            c.execute(self._q_agent, {"sid": sid, "now": now, "agent": agent_id})
            return created

    def last_agent(self, sid: str) -> Optional[str]:
        with self.db.tx() as c:
            return c.execute(self._q_last_agent, {"sid": sid}).scalar_one_or_none()

    def footprint(self) -> Dict[str, int]:
        with self.db.tx() as c:
            n = lambda q: int(c.execute(q).scalar_one())
            return {
                "tracked": n(select(func.count()).select_from(Session)),
                "histories": n(select(func.count(func.distinct(ChatMessage.session_id)))),
                "owners": n(select(func.count()).select_from(Session).where(Session.owner.is_not(None))),
                "last_agents": n(select(func.count()).select_from(Session).where(Session.last_agent.is_not(None))),
                "updated": n(select(func.count()).select_from(Session).where(Session.last_message_at.is_not(None))),
                "with_versions": n(select(func.count(func.distinct(JourneVersion.session_id)))),
            }

    def row_counts(self) -> Dict[str, int]:
        """Raw table sizes (for /v1/system/storage and the tests)."""
        with self.db.tx() as c:
            return {m.__tablename__: int(c.execute(select(func.count()).select_from(m)).scalar_one())
                    for m in (Session, ChatMessage, JourneVersion, JourneFact)}

    # ------------------------------------------------------------ chat history
    def append(self, sid: str, role: str, content: str, now: float) -> bool:
        """Add a turn. Returns True if this call created the conversation."""
        with self.db.tx() as c:
            created = self._ensure(c, sid, now)
            c.execute(self._q_seen_msg, {"sid": sid, "now": now})
            mid = c.execute(self._q_msg, {"sid": sid, "role": role, "content": content,
                                          "now": now}).inserted_primary_key[0]
            if mid % 10 == 0:          # prune now and then; history() reads only the newest anyway
                keep = (select(ChatMessage.id).where(ChatMessage.session_id == sid)
                        .order_by(ChatMessage.id.desc()).limit(self.max_messages))
                c.execute(delete(ChatMessage).where(ChatMessage.session_id == sid, ChatMessage.id.not_in(keep)))
            return created

    def history(self, sid: str) -> List[Tuple[str, str]]:
        with self.db.tx() as c:
            rows = c.execute(self._q_hist, {"sid": sid}).all()
        return [(r[0], r[1]) for r in reversed(rows)]

    def has_history(self, sid: str) -> bool:
        with self.db.tx() as c:
            return c.execute(self._q_has_hist, {"sid": sid}).first() is not None

    # ------------------------------------------------------------ Journe 2.0 versions
    def latest(self, sid: str) -> Optional[Tuple[int, str]]:
        """(version_number, digest) of the newest saved version."""
        with self.db.tx() as c:
            r = c.execute(self._q_latest, {"sid": sid}).first()
        return (int(r[0]), r[1]) if r else None

    def save_version(self, sid: str, state: Dict[str, Any], *, request_id: str, digest: str, now: float,
                     travel: bool = False, fingerprint: Optional[str] = None, hamper_sig: Optional[str] = None,
                     keys: Optional[List[str]] = None, max_travel: int = 20) -> Dict[str, Any]:
        """Write the state as a new version (a full snapshot of its facts) and prune old ones:
        the newest version is always kept (it IS the conversation's state), plus the last `max_travel`
        TimeTraveler versions."""
        rows = state_to_rows(state)
        with self.db.tx() as c:
            self._ensure(c, sid, now)
            cur = c.execute(self._q_maxes, {"sid": sid}).first()
            vnum = int(cur[0] or 0) + 1
            tnum = (int(cur[1] or 0) + 1) if travel else None
            c.execute(self._q_ins_version, {
                "session_id": sid, "version_number": vnum, "travel_number": tnum, "request_id": request_id[:64],
                "digest": digest, "fingerprint": fingerprint, "hamper_sig": hamper_sig, "keys_json": dumps(keys or []),
                "created_at": now})
            if rows:
                c.execute(self._q_ins_facts,
                          [{"session_id": sid, "version_number": vnum, "created_at": now, **r} for r in rows])
            # prune: not the newest, and either not a travel point or an old travel point
            if cur[0] is not None:
                tmin = (int(cur[1] or 0) + (1 if travel else 0)) - max_travel
                old = [r[0] for r in c.execute(self._q_prune, {"sid": sid, "v": vnum, "tmin": tmin})]
                if old:
                    for q in self._q_prune_del:
                        c.execute(q, {"sid": sid, "vs": old})
        return {"version_number": vnum, "travel_number": tnum, "request_id": request_id, "ts": now,
                "fingerprint": fingerprint, "hamper": hamper_sig, "keys": keys or []}

    def load_latest(self, sid: str) -> Tuple[Optional[Dict[str, Any]], Optional[int], Optional[str]]:
        """(state, version_number, digest) of the newest version in ONE transaction; (None, None, None) if new."""
        with self.db.tx() as c:
            r = c.execute(self._q_latest, {"sid": sid}).first()
            if r is None:
                return None, None, None
            rows = c.execute(self._q_facts, {"sid": sid, "v": r[0]}).all()
        return rows_to_state(rows), int(r[0]), r[1]

    def last_travel_fingerprint(self, sid: str) -> Optional[str]:
        with self.db.tx() as c:
            return c.execute(self._q_last_fp, {"sid": sid}).scalar_one_or_none()

    def sessions_with_history(self) -> List[str]:
        with self.db.tx() as c:
            return [r[0] for r in c.execute(select(func.distinct(ChatMessage.session_id)))]

    def load(self, sid: str, version_number: Optional[int] = None,
             travel_number: Optional[int] = None) -> Optional[Dict[str, Any]]:
        """A saved version as a state dict (the newest if no number is given). None if there is none."""
        with self.db.tx() as c:
            if travel_number is not None:
                version_number = c.execute(select(JourneVersion.version_number).where(
                    JourneVersion.session_id == sid, JourneVersion.travel_number == travel_number)).scalar_one_or_none()
            elif version_number is None:
                version_number = c.execute(select(func.max(JourneVersion.version_number))
                                           .where(JourneVersion.session_id == sid)).scalar_one_or_none()
            if version_number is None:
                return None
            rows = c.execute(select(JourneFact.key, JourneFact.value_json, JourneFact.agent_id, JourneFact.fact_ts,
                                    JourneFact.is_meta)
                             .where(JourneFact.session_id == sid, JourneFact.version_number == version_number)
                             .order_by(JourneFact.id)).all()
        return rows_to_state(rows)

    @staticmethod
    def _meta(r) -> Dict[str, Any]:
        return {"version": int(r.travel_number), "version_number": int(r.version_number), "request_id": r.request_id,
                "ts": r.created_at, "fingerprint": r.fingerprint, "hamper": r.hamper_sig, "keys": loads(r.keys_json)}

    def travel_versions(self, sid: str) -> List[Dict[str, Any]]:
        with self.db.tx() as c:
            rows = c.execute(select(JourneVersion).where(JourneVersion.session_id == sid,
                                                         JourneVersion.travel_number.is_not(None))
                             .order_by(JourneVersion.travel_number)).all()
        return [self._meta(r) for r in rows]

    def travel_index(self) -> Dict[str, List[Dict[str, Any]]]:
        out: Dict[str, List[Dict[str, Any]]] = {}
        with self.db.tx() as c:
            rows = c.execute(select(JourneVersion).where(JourneVersion.travel_number.is_not(None))
                             .order_by(JourneVersion.session_id, JourneVersion.travel_number)).all()
        for r in rows:
            out.setdefault(r.session_id, []).append(self._meta(r))
        return out

    def delete_versions(self, sid: str) -> None:
        with self.db.tx() as c:
            c.execute(delete(JourneFact).where(JourneFact.session_id == sid))
            c.execute(delete(JourneVersion).where(JourneVersion.session_id == sid))


def now() -> float:
    return time.time()
