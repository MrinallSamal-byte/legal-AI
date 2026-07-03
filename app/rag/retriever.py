"""Retrieval pipeline: chunk, embed (text enriched with citation + topical keywords),
index, retrieve, and decide whether there is *sufficient grounding* to answer at all.

The grounding decision is what lets Lexa abstain on off-topic questions instead of
forcing an answer out of unrelated passages."""
from __future__ import annotations

import re
from dataclasses import dataclass

import numpy as np

from ..config import settings
from .corpus import SEED_DOCS
from .embeddings import get_embedder
from .store import NumpyVectorStore, Record

_STOP = {
    "what", "does", "do", "the", "a", "an", "is", "are", "was", "were", "of", "to", "in",
    "on", "and", "or", "for", "with", "that", "this", "my", "how", "can", "could", "would",
    "should", "when", "where", "which", "who", "whom", "about", "into", "under", "law",
    "laws", "legal", "mean", "means", "explain", "tell", "give", "need", "want", "please",
}


def _content_terms(text: str) -> set[str]:
    return {t for t in re.findall(r"[a-z]{4,}", (text or "").lower()) if t not in _STOP}


@dataclass
class GroundedFact:
    id: str
    text: str
    citation: str
    source_id: str
    source_url: str
    effective_date: str
    keywords: str = ""
    score: float = 0.0


def chunk_text(text: str, max_words: int = 120, overlap: int = 25) -> list[str]:
    sentences = re.split(r"(?<=[.;:])\s+", text.strip())
    chunks, cur, count = [], [], 0
    for s in sentences:
        w = len(s.split())
        if count + w > max_words and cur:
            chunks.append(" ".join(cur))
            cur = cur[-overlap:] if overlap else []
            count = sum(len(x.split()) for x in cur)
        cur.append(s)
        count += w
    if cur:
        chunks.append(" ".join(cur))
    return chunks or [text]


class Retriever:
    def __init__(self):
        self.embedder = get_embedder()
        self.store = NumpyVectorStore(settings.vector_store_path)

    def is_empty(self) -> bool:
        return len(self.store) == 0

    def _prepare(self, docs: list[Record]) -> tuple[np.ndarray, list[Record]]:
        """Chunk, then embed each chunk enriched with its citation + topical keywords so
        natural-language questions retrieve the right provision. The stored/displayed text
        stays the verbatim passage."""
        records: list[Record] = []
        embed_texts: list[str] = []
        for d in docs:
            chunks = chunk_text(d.text)
            kw = getattr(d, "keywords", "") or ""
            for i, ch in enumerate(chunks):
                rid = d.id if len(chunks) == 1 else f"{d.id}#chunk{i}"
                records.append(Record(id=rid, text=ch, citation=d.citation,
                                      source_id=d.source_id, source_url=d.source_url,
                                      effective_date=d.effective_date, keywords=kw))
                embed_texts.append(f"{d.citation}. {kw}. {ch}")
        vectors = self.embedder.embed(embed_texts)
        return vectors, records

    def build_index(self, docs: list[Record]) -> int:
        """Replace the whole store with these docs (chunked + embedded)."""
        vectors, records = self._prepare(docs)
        self.store.replace(vectors, records)
        return len(records)

    def append_index(self, docs: list[Record]) -> int:
        """Merge these docs into whatever's already in the store (e.g. from a prior
        ingestion run), instead of replacing it. A doc whose id was already indexed is
        updated in place rather than duplicated."""
        vectors, records = self._prepare(docs)
        self.store.append(vectors, records)
        return len(self.store)

    def ensure_seeded(self) -> None:
        if self.is_empty():
            self.build_index(SEED_DOCS)

    def retrieve(self, question: str, jurisdiction: str = "US", k: int = 4,
                 min_score: float | None = None) -> list[GroundedFact]:
        self.ensure_seeded()
        floor = settings.grounding_floor if min_score is None else min_score
        qvec = self.embedder.embed([question])[0].astype(np.float32)
        hits = self.store.search(qvec, k=k)
        return [GroundedFact(id=r.id, text=r.text, citation=r.citation, source_id=r.source_id,
                             source_url=r.source_url, effective_date=r.effective_date,
                             keywords=getattr(r, 'keywords', ''), score=round(s, 4))
                for r, s in hits if s >= floor]


    def live_retrieve(self, question: str, queries: list[str] | None = None,
                      client=None) -> list[GroundedFact]:
        """Fetch from real-time government/public legal APIs, embed on the fly, and rank
        against the question. Returns [] if live sources are disabled. Per-source failures
        are caught so one flaky API never breaks the answer. Every (source, query) pair is
        fired concurrently - run sequentially this can be up to source_count x query_count
        blocking HTTP round-trips (e.g. 3 sources x 3 queries = 9) added to every answer's
        latency; in parallel it costs about one round-trip."""
        from concurrent.futures import ThreadPoolExecutor
        from .live_sources import enabled_source_names, get_live_sources
        if not enabled_source_names():
            return []
        import httpx
        own = client is None
        c = client or httpx.Client(timeout=settings.request_timeout_seconds)
        try:
            qs = [question, *(queries or [])][:3]
            sources = get_live_sources(c)
            tasks = [(src, q) for src in sources for q in qs]
            docs, seen = [], set()
            with ThreadPoolExecutor(max_workers=max(1, len(tasks))) as pool:
                for result in pool.map(lambda t: self._safe_search(*t), tasks):
                    for d in result:
                        if d.id not in seen:
                            seen.add(d.id)
                            docs.append(d)
            if not docs:
                return []
            qvec = self.embedder.embed([question])[0].astype(np.float32)
            mat = self.embedder.embed([f"{d.citation}. {d.text}" for d in docs])
            sims = mat @ qvec
            facts = [GroundedFact(id=d.id, text=d.text, citation=d.citation,
                                  source_id=d.source_id, source_url=d.source_url,
                                  effective_date=d.effective_date, keywords="",
                                  score=round(float(sc), 4))
                     for d, sc in zip(docs, sims)]
            facts.sort(key=lambda f: -f.score)
            return facts[:max(6, settings.live_results_per_source)]
        finally:
            if own:
                c.close()

    @staticmethod
    def _safe_search(src, query: str):
        try:
            return src.search(query, settings.live_results_per_source)
        except Exception as e:  # noqa: BLE001
            from ..logging_config import get_logger
            get_logger("lexa.live").warning("live source failed", extra={
                "extra_fields": {"source": getattr(src, "name", "?"), "error": str(e)}})
            return []


_retriever: Retriever | None = None


def get_retriever() -> Retriever:
    global _retriever
    if _retriever is None:
        _retriever = Retriever()
    return _retriever


def has_sufficient_grounding(facts: list[GroundedFact]) -> bool:
    """Legacy len-based check (kept for the back-compat shim)."""
    return len(facts) > 0


def is_grounded(question: str, facts: list[GroundedFact]) -> bool:
    """Decide whether retrieved facts are strong enough to answer, else abstain.

    Rule: need a non-empty result whose top score clears the floor; if the top score is
    merely mediocre (below `grounding_strong`), also require that the question shares at
    least one meaningful content word with the retrieved passages. This filters off-topic
    questions (no shared vocabulary) while still answering on-topic paraphrases that score
    well. With a semantic embedder the score gap widens and this becomes even cleaner."""
    if not facts:
        return False
    top = facts[0].score
    if top < settings.grounding_floor:
        return False
    # The offline lexical (hashing) embedder gives false-friend matches, so always require
    # a real shared term there. A semantic embedder is trustworthy on score alone.
    lexical = settings.embeddings_backend == "hashing"
    if not lexical and top >= settings.grounding_strong:
        return True
    qterms = _content_terms(question)
    if not qterms:
        return True
    blob = " ".join(f"{f.citation} {f.keywords} {f.text}" for f in facts).lower()
    return any(t in blob for t in qterms)
