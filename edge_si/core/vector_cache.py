"""
Cached layer: "customized vector database cache of cross-linked vectors".

Each user prompt is stored as a CacheEntry holding:
  * its embedding vector
  * metadata: the routing path the system chose + any raw product converted
    into metadata (notes: "converting raw product to metadata and routing path
    should be stored in cached layer")
  * cross-links: ids of other cached prompts that are semantically close, so
    the cache forms a graph rather than a flat list (used later by the
    Treewinder bot and the secondary cached organizer)

Search is a single matrix-vector product over an in-memory float32 matrix.
Eviction is TTL + LRU. The layer persists to disk as JSON + .npy so the cache
survives server restarts ("every layer memory is stored, fetched, fixed and
updated" - the Human SI layer in Part 8 will edit this store).
"""
from __future__ import annotations

import json
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np


@dataclass
class CacheEntry:
    id: str
    prompt: str
    metadata: Dict[str, Any] = field(default_factory=dict)
    links: List[str] = field(default_factory=list)
    hits: int = 0
    created_at: float = field(default_factory=time.time)
    last_used: float = field(default_factory=time.time)
    valid: bool = True  # a CRAG/Human SI correction can invalidate a cached route


class VectorCache:
    def __init__(
        self,
        dim: int,
        max_entries: int = 5000,
        ttl_seconds: int = 7 * 24 * 3600,
        cross_link_threshold: float = 0.7,
        persist_dir: Optional[Path] = None,
        name: str = "prompt_cache",
    ):
        self.dim = dim
        self.max_entries = max_entries
        self.ttl = ttl_seconds
        self.cross_link_threshold = cross_link_threshold
        self.persist_dir = persist_dir
        self.name = name
        self._lock = threading.RLock()
        self._entries: Dict[str, CacheEntry] = {}
        self._ids: List[str] = []  # row order of self._matrix
        self._matrix = np.zeros((0, dim), dtype=np.float32)
        self.stats = {"lookups": 0, "hits": 0, "inserts": 0, "evictions": 0}
        if persist_dir:
            self._load()

    # ------------------------------------------------------------------ query
    def search(
        self, vector: np.ndarray, k: int = 5, only_valid: bool = True, count: bool = True
    ) -> List[Tuple[CacheEntry, float]]:
        with self._lock:
            if count:
                self.stats["lookups"] += 1
            if not self._ids:
                return []
            sims = self._matrix @ vector.astype(np.float32)
            order = np.argsort(-sims)
            out: List[Tuple[CacheEntry, float]] = []
            now = time.time()
            for row in order:
                e = self._entries[self._ids[row]]
                if only_valid and not e.valid:
                    continue
                if now - e.created_at > self.ttl:
                    continue
                out.append((e, float(sims[row])))
                if len(out) >= k:
                    break
            return out

    def get(self, entry_id: str) -> Optional[CacheEntry]:
        return self._entries.get(entry_id)

    def touch(self, entry_id: str) -> None:
        with self._lock:
            e = self._entries.get(entry_id)
            if e:
                e.hits += 1
                e.last_used = time.time()
                self.stats["hits"] += 1

    # ----------------------------------------------------------------- mutate
    def add(self, prompt: str, vector: np.ndarray, metadata: Dict[str, Any]) -> CacheEntry:
        with self._lock:
            self._evict_if_needed()
            entry = CacheEntry(id=uuid.uuid4().hex[:12], prompt=prompt, metadata=metadata)
            # cross-link with semantically close neighbours (both directions)
            for other, sim in self.search(vector, k=5, only_valid=False, count=False):
                if sim >= self.cross_link_threshold:
                    entry.links.append(other.id)
                    if entry.id not in other.links:
                        other.links.append(entry.id)
            self._entries[entry.id] = entry
            self._ids.append(entry.id)
            self._matrix = np.vstack([self._matrix, vector.astype(np.float32)[None, :]])
            self.stats["inserts"] += 1
            self._save()
            return entry

    def invalidate(self, entry_id: str, reason: str = "") -> bool:
        with self._lock:
            e = self._entries.get(entry_id)
            if not e:
                return False
            e.valid = False
            e.metadata["invalidated_reason"] = reason
            self._save()
            return True

    def update_metadata(self, entry_id: str, **changes: Any) -> bool:
        with self._lock:
            e = self._entries.get(entry_id)
            if not e:
                return False
            e.metadata.update(changes)
            self._save()
            return True

    def remove(self, entry_id: str) -> bool:
        with self._lock:
            if entry_id not in self._entries:
                return False
            row = self._ids.index(entry_id)
            self._ids.pop(row)
            self._matrix = np.delete(self._matrix, row, axis=0)
            del self._entries[entry_id]
            for e in self._entries.values():
                if entry_id in e.links:
                    e.links.remove(entry_id)
            self._save()
            return True

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._ids.clear()
            self._matrix = np.zeros((0, self.dim), dtype=np.float32)
            self._save()

    def _evict_if_needed(self) -> None:
        now = time.time()
        expired = [i for i, e in self._entries.items() if now - e.created_at > self.ttl]
        for i in expired:
            self.remove(i)
            self.stats["evictions"] += 1
        while len(self._entries) >= self.max_entries:
            lru = min(self._entries.values(), key=lambda e: e.last_used)
            self.remove(lru.id)
            self.stats["evictions"] += 1

    # ------------------------------------------------------------ introspect
    def __len__(self) -> int:
        return len(self._entries)

    def entries(self) -> List[CacheEntry]:
        return list(self._entries.values())

    def summary(self) -> Dict[str, Any]:
        s = dict(self.stats)
        s["size"] = len(self)
        s["hit_rate"] = round(s["hits"] / s["lookups"], 3) if s["lookups"] else 0.0
        s["cross_links"] = sum(len(e.links) for e in self._entries.values()) // 2
        return s

    # ------------------------------------------------------------ persistence
    def _paths(self) -> Tuple[Path, Path]:
        assert self.persist_dir is not None
        return self.persist_dir / f"{self.name}.json", self.persist_dir / f"{self.name}.npy"

    def _save(self) -> None:
        if not self.persist_dir:
            return
        self.persist_dir.mkdir(parents=True, exist_ok=True)
        meta_path, vec_path = self._paths()
        payload = {"dim": self.dim, "ids": self._ids, "entries": [asdict(self._entries[i]) for i in self._ids]}
        tmp = meta_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, indent=1, default=str), encoding="utf-8")
        tmp.replace(meta_path)
        np.save(vec_path, self._matrix)

    def _load(self) -> None:
        meta_path, vec_path = self._paths()
        if not (meta_path.exists() and vec_path.exists()):
            return
        try:
            payload = json.loads(meta_path.read_text(encoding="utf-8"))
            matrix = np.load(vec_path)
            if payload.get("dim") != self.dim or matrix.shape[0] != len(payload["ids"]):
                print(f"[edge_si] cache '{self.name}' on disk does not match config; starting fresh")
                return
            self._ids = list(payload["ids"])
            self._entries = {d["id"]: CacheEntry(**d) for d in payload["entries"]}
            self._matrix = matrix.astype(np.float32)
        except Exception as exc:  # corrupted cache must never take the server down
            print(f"[edge_si] could not load cache '{self.name}': {exc}; starting fresh")
