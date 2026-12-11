"""
Tamper-evident, append-only ledger (the Treewinder's book).

Every block stores the hash of the block before it:

    block_n.hash = H( canonical_json(block_n without hash) )     where block_n contains prev_hash = block_{n-1}.hash

so changing, deleting or reordering ANY past block breaks every hash after
it, and verify() points at the first broken block. If EDGE_SI_LEDGER_KEY is
set, H is HMAC-SHA256 with that secret, so someone who can edit the file
still cannot forge valid hashes without the key. Otherwise H is SHA-256.

Storage is a JSON-lines file (one block per line, fsync'd) - easy to ship to
MongoDB / S3 / a blockchain anchor later without changing the interface.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

GENESIS_HASH = "0" * 64


def canonical(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str).encode()


@dataclass
class Block:
    index: int
    ts: float
    kind: str                       # route | organizer | crag | global_crag | correction | human ...
    request_id: str
    session_id: str
    agent_id: Optional[str]
    verdict: Optional[str]          # PASS | FAIL | None
    payload: Dict[str, Any]
    prev_hash: str
    hash: str = ""
    signed: bool = False

    def body(self) -> Dict[str, Any]:
        d = asdict(self)
        d.pop("hash")
        return d


@dataclass
class VerifyReport:
    valid: bool
    blocks: int
    head_hash: str
    first_bad_index: Optional[int] = None
    problem: Optional[str] = None
    signed: bool = False
    checked_at: float = field(default_factory=time.time)


class Ledger:
    def __init__(self, path: Optional[Path] = None, secret: Optional[str] = None):
        self.path = Path(path) if path else None
        self._key = (secret if secret is not None else os.getenv("EDGE_SI_LEDGER_KEY", "")).encode() or None
        self._lock = threading.Lock()
        self._blocks: List[Block] = []
        self._file_size = 0
        if self.path and self.path.exists():
            self._load()

    # ------------------------------------------------------------- hashing
    def _hash(self, body: Dict[str, Any]) -> str:
        data = canonical(body)
        if self._key:
            return hmac.new(self._key, data, hashlib.sha256).hexdigest()
        return hashlib.sha256(data).hexdigest()

    @property
    def signed(self) -> bool:
        return self._key is not None

    @property
    def head_hash(self) -> str:
        return self._blocks[-1].hash if self._blocks else GENESIS_HASH

    def __len__(self) -> int:
        return len(self._blocks)

    # -------------------------------------------------------------- append
    def append(self, kind: str, request_id: str, session_id: str, payload: Dict[str, Any],
               agent_id: Optional[str] = None, verdict: Optional[str] = None) -> Block:
        with self._lock:
            self._resync()
            b = Block(index=len(self._blocks), ts=time.time(), kind=kind, request_id=request_id,
                      session_id=session_id, agent_id=agent_id, verdict=verdict,
                      payload=json.loads(canonical(payload)),  # freeze: JSON-safe deep copy
                      prev_hash=self.head_hash, signed=self.signed)
            b.hash = self._hash(b.body())
            self._blocks.append(b)
            if self.path:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with open(self.path, "a", encoding="utf-8") as f:
                    f.write(json.dumps(asdict(b), ensure_ascii=False, default=str) + "\n")
                    f.flush()
                    os.fsync(f.fileno())
                self._file_size = self.path.stat().st_size
            return b

    # -------------------------------------------------------------- verify
    def verify(self, from_disk: bool = True) -> VerifyReport:
        """Recompute the whole chain. Reads the file again by default, so edits made on disk are caught."""
        blocks = self._read_file() if (from_disk and self.path and self.path.exists()) else list(self._blocks)
        prev = GENESIS_HASH
        for i, b in enumerate(blocks):
            if b.index != i:
                return VerifyReport(False, len(blocks), prev, i, f"block {i} has index {b.index} (deleted or reordered)", self.signed)
            if b.prev_hash != prev:
                return VerifyReport(False, len(blocks), prev, i, f"block {i} prev_hash does not match block {i - 1}", self.signed)
            if b.signed != self.signed:
                return VerifyReport(False, len(blocks), prev, i, f"block {i} signing mode differs from this ledger's key", self.signed)
            if self._hash(b.body()) != b.hash:
                return VerifyReport(False, len(blocks), prev, i, f"block {i} content was modified", self.signed)
            prev = b.hash
        return VerifyReport(True, len(blocks), prev, None, None, self.signed)

    # --------------------------------------------------------------- query
    def blocks(self, *, request_id: Optional[str] = None, agent_id: Optional[str] = None,
               kind: Optional[str] = None, session_id: Optional[str] = None,
               limit: int = 100, offset: int = 0, newest_first: bool = True) -> List[Block]:
        it: Iterator[Block] = reversed(self._blocks) if newest_first else iter(self._blocks)
        out: List[Block] = []
        skipped = 0
        for b in it:
            if request_id and b.request_id != request_id:
                continue
            if agent_id and b.agent_id != agent_id:
                continue
            if kind and b.kind != kind:
                continue
            if session_id and b.session_id != session_id:
                continue
            if skipped < offset:
                skipped += 1
                continue
            out.append(b)
            if len(out) >= limit:
                break
        return out

    def all(self) -> List[Block]:
        return list(self._blocks)

    # ---------------------------------------------------------- persistence
    def _read_file(self) -> List[Block]:
        out = []
        with open(self.path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    out.append(Block(**json.loads(line)))
        return out

    def _resync(self) -> None:
        """Another process (e.g. scripts/deploy_vpc.py --offline) appended to the file: adopt its blocks
        so the chain continues from the real head instead of forking."""
        if not self.path or not self.path.exists():
            return
        if self.path.stat().st_size != self._file_size:
            blocks = self._read_file()
            if len(blocks) > len(self._blocks) and all(
                    a.hash == b.hash for a, b in zip(self._blocks, blocks)):
                self._blocks = blocks
            self._file_size = self.path.stat().st_size

    def _load(self) -> None:
        try:
            self._blocks = self._read_file()
            self._file_size = self.path.stat().st_size
        except Exception as exc:
            # never silently start a fresh chain on top of a corrupted file: keep it, start a new file
            bad = self.path.with_suffix(f".corrupt-{int(time.time())}")
            self.path.rename(bad)
            print(f"[edge_si] ledger file unreadable ({exc}); moved to {bad.name} and started a new ledger")
            self._blocks = []
