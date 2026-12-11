"""
Embedding layer: "user's prompt -> embedded into vectors of tokens".

Two interchangeable backends:
  * HashingEmbedder  - offline, deterministic, no model download. Uses word
    unigrams + bigrams + character trigrams hashed into a fixed-size vector
    (signed feature hashing, sublinear TF, L2-normalised). Good enough for
    semantic-ish routing in a live demo and runs in microseconds.
  * SentenceTransformerEmbedder - real neural embeddings when
    `sentence-transformers` is installed (EDGE_SI_EMBEDDER=sentence-transformers).
"""
from __future__ import annotations

import hashlib
import re
from abc import ABC, abstractmethod
from functools import lru_cache
from typing import List

import numpy as np

_TOKEN_RE = re.compile(r"[a-z0-9]+")

# Small stop-word list: these carry no routing signal.
STOPWORDS = frozenset(
    "a an the and or but if of to in on for with at by from is are was were be been "
    "i me my we our you your it its this that these those please can could would should "
    "will do does did have has had need want get make give".split()
)


def tokenize(text: str) -> List[str]:
    return [t for t in _TOKEN_RE.findall(text.lower()) if t not in STOPWORDS]


def _stem(tok: str) -> str:
    """Very light suffix stripping so 'hampers'/'hamper', 'routing'/'route' collide."""
    for suf in ("ing", "ers", "ies", "es", "ed", "er", "s"):
        if len(tok) > len(suf) + 2 and tok.endswith(suf):
            return tok[: -len(suf)]
    return tok


class Embedder(ABC):
    dim: int
    name: str

    @abstractmethod
    def embed(self, text: str) -> np.ndarray: ...

    def embed_many(self, texts: List[str]) -> np.ndarray:
        return np.vstack([self.embed(t) for t in texts]) if texts else np.zeros((0, self.dim))


class HashingEmbedder(Embedder):
    name = "hashing"

    def __init__(self, dim: int = 512):
        self.dim = dim

    def _bucket(self, feature: str):
        h = hashlib.blake2b(feature.encode(), digest_size=8).digest()
        idx = int.from_bytes(h[:4], "little") % self.dim
        sign = 1.0 if h[4] & 1 else -1.0
        return idx, sign

    def embed(self, text: str) -> np.ndarray:
        return _cached_hash_embed(self, text)

    def _embed_uncached(self, text: str) -> np.ndarray:
        vec = np.zeros(self.dim, dtype=np.float32)
        toks = [_stem(t) for t in tokenize(text)]
        feats: List[tuple] = []
        for t in toks:
            feats.append(("w:" + t, 1.0))
            padded = f"#{t}#"
            for i in range(len(padded) - 2):
                feats.append(("c:" + padded[i : i + 3], 0.35))
        for a, b in zip(toks, toks[1:]):
            feats.append((f"b:{a}_{b}", 0.6))
        for f, w in feats:
            idx, sign = self._bucket(f)
            vec[idx] += sign * w
        # sublinear scaling then L2 normalise
        vec = np.sign(vec) * np.log1p(np.abs(vec))
        n = np.linalg.norm(vec)
        return vec / n if n > 0 else vec


@lru_cache(maxsize=4096)
def _cached_hash_embed_key(dim: int, text: str) -> bytes:
    return HashingEmbedder(dim)._embed_uncached(text).tobytes()


def _cached_hash_embed(emb: HashingEmbedder, text: str) -> np.ndarray:
    return np.frombuffer(_cached_hash_embed_key(emb.dim, text), dtype=np.float32).copy()


class SentenceTransformerEmbedder(Embedder):
    name = "sentence-transformers"

    def __init__(self, model_name: str):
        from sentence_transformers import SentenceTransformer  # optional dependency

        self._model = SentenceTransformer(model_name)
        self.dim = int(self._model.get_sentence_embedding_dimension())

    def embed(self, text: str) -> np.ndarray:
        v = self._model.encode(text, normalize_embeddings=True)
        return np.asarray(v, dtype=np.float32)


def build_embedder(backend: str, dim: int, st_model: str) -> Embedder:
    if backend == "sentence-transformers":
        try:
            return SentenceTransformerEmbedder(st_model)
        except Exception as exc:  # pragma: no cover - fallback path
            print(f"[edge_si] sentence-transformers unavailable ({exc}); falling back to hashing embedder")
    return HashingEmbedder(dim)


def cosine(a: np.ndarray, b: np.ndarray) -> float:
    na, nb = np.linalg.norm(a), np.linalg.norm(b)
    if na == 0 or nb == 0:
        return 0.0
    return float(np.dot(a, b) / (na * nb))
