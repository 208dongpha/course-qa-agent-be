"""Lightweight BM25 sparse vector encoder for Qdrant native hybrid search.

Designed for bilingual Vietnamese + English + technical/code course materials:
- Normalizes Unicode to NFC so decomposed PDF diacritics match browser input.
- Preserves dotted/dunder/symbolic code tokens (``re.sub``, ``__init__``, ``c++``)
  alongside their sub-tokens and programming keywords (``in``, ``if``, ``for``).
- Adds adjacent word bigrams (weighted at ``0.5``) to capture Vietnamese compound
  terms (e.g., ``con_trỏ``, ``kế_thừa``) without heavyweight segmentation models.
- Computes BM25 TF saturation and document length normalization locally while
  delegating corpus-wide IDF weighting to Qdrant via ``Modifier.IDF``.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from itertools import pairwise

from qdrant_client.http.models import SparseVector

BM25_VECTOR_NAME: str = "bm25"
BM25_K1: float = 1.2
BM25_B: float = 0.75
BM25_AVG_DOC_LEN: float = 120.0
BM25_BIGRAM_WEIGHT: float = 0.5

_CODE_TOKEN_RE = re.compile(
    r"(?:[a-z0-9_]+(?:\.[a-z0-9_]+)+|__[a-z0-9_]+__|[a-z]+\+\+|c#)",
    re.UNICODE,
)
_WORD_TOKEN_RE = re.compile(r"\w+", re.UNICODE)


def _hash_token(token: str) -> int:
    """Hash a token deterministically into a non-negative 31-bit Qdrant sparse index."""
    digest = hashlib.blake2b(token.encode("utf-8"), digest_size=4).digest()
    return int.from_bytes(digest, "big") & 0x7FFFFFFF


def tokenize_bm25(text: str) -> tuple[list[str], list[str]]:
    """Extract normalized unigram/code tokens and adjacent word bigrams."""
    if not text:
        return [], []

    normalized = unicodedata.normalize("NFC", text).casefold()
    word_tokens = [
        tok for tok in _WORD_TOKEN_RE.findall(normalized) if tok.strip("_")
    ]
    code_tokens = _CODE_TOKEN_RE.findall(normalized)

    word_set = set(word_tokens)
    base_tokens: list[str] = list(word_tokens)
    for compound in code_tokens:
        if compound not in word_set:
            base_tokens.append(compound)
        for part in compound.split("."):
            stripped = part.strip("_")
            if stripped and stripped != part and stripped not in word_set:
                base_tokens.append(stripped)

    bigrams = [f"{left}_{right}" for left, right in pairwise(word_tokens)]
    return base_tokens, bigrams


def encode_bm25_document(
    text: str,
    *,
    k1: float = BM25_K1,
    b: float = BM25_B,
    avg_doc_len: float = BM25_AVG_DOC_LEN,
) -> SparseVector:
    """Encode a document chunk into a Qdrant BM25 TF-saturated sparse vector."""
    base_tokens, bigrams = tokenize_bm25(text)
    doc_len = len(base_tokens)
    if doc_len == 0:
        return SparseVector(indices=[], values=[])

    raw_tf: dict[int, float] = {}
    for token in base_tokens:
        idx = _hash_token(token)
        raw_tf[idx] = raw_tf.get(idx, 0.0) + 1.0
    for bigram in bigrams:
        idx = _hash_token(bigram)
        raw_tf[idx] = raw_tf.get(idx, 0.0) + BM25_BIGRAM_WEIGHT

    length_norm = 1.0 - b + b * (doc_len / avg_doc_len)
    sorted_indices = sorted(raw_tf)
    values = [
        (raw_tf[idx] * (k1 + 1.0)) / (raw_tf[idx] + k1 * length_norm)
        for idx in sorted_indices
    ]
    return SparseVector(indices=sorted_indices, values=values)


def encode_bm25_query(text: str) -> SparseVector:
    """Encode a search query into a Qdrant sparse vector for Modifier.IDF scoring."""
    base_tokens, bigrams = tokenize_bm25(text)
    if not base_tokens:
        return SparseVector(indices=[], values=[])

    weights: dict[int, float] = {}
    for token in base_tokens:
        idx = _hash_token(token)
        weights[idx] = 1.0
    for bigram in bigrams:
        idx = _hash_token(bigram)
        weights[idx] = max(weights.get(idx, 0.0), BM25_BIGRAM_WEIGHT)

    sorted_indices = sorted(weights)
    return SparseVector(
        indices=sorted_indices,
        values=[weights[idx] for idx in sorted_indices],
    )
