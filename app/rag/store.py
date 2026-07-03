"""Persistent numpy-backed vector store: real cosine-similarity search over stored
embeddings. Adequate for small/medium corpora and fully offline. For large-scale
production, swap this class for pgvector / Qdrant / Weaviate behind the same interface."""
from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass

import numpy as np


@dataclass
class Record:
    id: str
    text: str
    citation: str
    source_id: str
    source_url: str
    effective_date: str
    keywords: str = ""


class NumpyVectorStore:
    def __init__(self, path: str):
        self.path = path
        self.vectors: np.ndarray | None = None
        self.records: list[Record] = []
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        self._load()

    @property
    def _vec_file(self) -> str:
        return self.path + ".npy"

    @property
    def _meta_file(self) -> str:
        return self.path + ".json"

    def _load(self) -> None:
        if os.path.exists(self._vec_file) and os.path.exists(self._meta_file):
            self.vectors = np.load(self._vec_file)
            with open(self._meta_file) as f:
                self.records = [Record(**r) for r in json.load(f)]

    def save(self) -> None:
        if self.vectors is not None:
            np.save(self._vec_file, self.vectors)
        with open(self._meta_file, "w") as f:
            json.dump([asdict(r) for r in self.records], f)

    def __len__(self) -> int:
        return len(self.records)

    def replace(self, vectors: np.ndarray, records: list[Record]) -> None:
        self.vectors = vectors.astype(np.float32)
        self.records = records
        self.save()

    def append(self, vectors: np.ndarray, records: list[Record]) -> None:
        """Merge into whatever's already in the store: a record whose id is already
        present is overwritten in place (so re-running the same ingestion is
        idempotent instead of duplicating), everything else is added."""
        vectors = vectors.astype(np.float32)
        if self.vectors is None or len(self.records) == 0:
            self.vectors, self.records = vectors, list(records)
            self.save()
            return
        by_id = {r.id: i for i, r in enumerate(self.records)}
        new_vecs, new_recs = [], []
        for rec, vec in zip(records, vectors):
            if rec.id in by_id:
                idx = by_id[rec.id]
                self.records[idx] = rec
                self.vectors[idx] = vec
            else:
                new_recs.append(rec)
                new_vecs.append(vec)
        if new_recs:
            self.records.extend(new_recs)
            self.vectors = np.vstack([self.vectors, np.array(new_vecs, dtype=np.float32)])
        self.save()

    def search(self, query_vec: np.ndarray, k: int = 4) -> list[tuple[Record, float]]:
        if self.vectors is None or len(self.records) == 0:
            return []
        sims = self.vectors @ query_vec  # both L2-normalized => cosine similarity
        k = min(k, len(self.records))
        top = np.argsort(-sims)[:k]
        return [(self.records[i], float(sims[i])) for i in top]
