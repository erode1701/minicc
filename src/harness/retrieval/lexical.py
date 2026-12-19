"""Shared Chinese/English tokenization, BM25 scoring, and hybrid semantic blending."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
import logging
import math
import re
import warnings

_TOKEN_RE = re.compile(r"[\u3400-\u9fff]+|[a-z0-9]+(?:[-_][a-z0-9]+)*", re.IGNORECASE)
_CJK_RE = re.compile(r"[\u3400-\u9fff]+")
_STOP_WORDS = {
    "a", "an", "and", "are", "as", "at", "be", "by", "do", "for", "from", "how",
    "i", "in", "is", "it", "me", "my", "of", "on", "or", "please", "that", "the",
    "this", "to", "use", "using", "with",
}


def tokenize(text: str, *, drop_stopwords: bool = False) -> list[str]:
    """Segment Chinese with jieba search mode (silencing startup logs) and extract English terms."""
    terms: list[str] = []
    for chunk in _TOKEN_RE.findall(text.casefold()):
        if _CJK_RE.fullmatch(chunk):
            try:
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore", SyntaxWarning)
                    import jieba

                jieba.setLogLevel(logging.ERROR)
                terms.extend(term.strip() for term in jieba.cut_for_search(chunk) if term.strip())
            except ImportError:
                terms.extend(chunk[pos : pos + 2] for pos in range(max(1, len(chunk) - 1)))
        else:
            if len(chunk) > 1 and (not drop_stopwords or chunk not in _STOP_WORDS):
                terms.append(chunk)
            for part in chunk.replace("_", "-").split("-"):
                if len(part) > 1 and part != chunk and (not drop_stopwords or part not in _STOP_WORDS):
                    terms.append(part)
    return terms


def corpus_stats(documents: list[Counter[str]]) -> tuple[dict[str, int], float]:
    df: dict[str, int] = {}
    for doc in documents:
        for term in doc:
            df[term] = df.get(term, 0) + 1
    avg_len = sum(sum(doc.values()) for doc in documents) / max(1, len(documents))
    return df, avg_len


def bm25_score(
    query: set[str], document: Counter[str], df: dict[str, int], doc_count: int, average_length: float,
) -> float:
    if not query or not document:
        return 0.0
    k1, b = 1.2, 0.75
    doc_length = sum(document.values())
    score = 0.0
    for term in query & document.keys():
        freq = float(document[term])
        idf = math.log(1 + (doc_count - df.get(term, 0) + 0.5) / (df.get(term, 0) + 0.5))
        score += idf * freq * (k1 + 1) / (freq + k1 * (1 - b + b * doc_length / max(1.0, average_length)))
    return score


def cosine_similarity(first: list[float], second: list[float]) -> float | None:
    if len(first) != len(second) or not first:
        return None
    dot = sum(a * b for a, b in zip(first, second, strict=True))
    norm_a = math.sqrt(sum(v * v for v in first))
    norm_b = math.sqrt(sum(v * v for v in second))
    return dot / (norm_a * norm_b) if norm_a and norm_b else None


def blend_hybrid_score(
    lexical_score: float, query_vector: list[float] | None, item_vector: list[float] | None,
) -> tuple[float, bool]:
    if not query_vector or not item_vector:
        return lexical_score, False
    cosine = cosine_similarity(query_vector, item_vector)
    if cosine is None:
        return lexical_score, False
    semantic = max(0.0, min(1.0, (cosine - 0.15) / 0.7))
    return 0.62 * lexical_score + 0.38 * semantic, True


def embed_batch(
    embedder: Callable[[str], tuple[str, list[float]] | None] | None, texts: list[str],
) -> list[tuple[str, list[float]] | None]:
    if embedder is None or not texts:
        return [None] * len(texts)
    batch = getattr(embedder, "embed_many", None)
    return batch(texts) if callable(batch) else [embedder(text) for text in texts]


def normalize_whitespace(text: str) -> str:
    return " ".join(text.casefold().split())
