"""Unit tests for the Vietnamese/English/Code BM25 sparse vector encoder."""

from __future__ import annotations

import unicodedata

from app.config import Settings
from app.services.vector_store.bm25_sparse import (
    BM25_VECTOR_NAME,
    encode_bm25_document,
    encode_bm25_query,
    tokenize_bm25,
)


def test_hybrid_search_enabled_defaults_to_true() -> None:
    assert Settings().hybrid_search_enabled is True
    assert BM25_VECTOR_NAME == "bm25"


def test_nfc_normalization_matches_decomposed_vietnamese_pdf_text() -> None:
    nfc_text = "Cú pháp con trỏ và kế thừa trong C++"
    nfd_text = unicodedata.normalize("NFD", nfc_text)
    doc_vec = encode_bm25_document(nfd_text)
    query_vec = encode_bm25_query(nfc_text)
    assert doc_vec.indices == query_vec.indices
    assert len(doc_vec.indices) > 0


def test_preserves_code_symbols_and_python_keywords() -> None:
    tokens, bigrams = tokenize_bm25("Use re.sub and __init__ in C++ with if elif else")
    assert "re.sub" in tokens
    assert "re" in tokens
    assert "sub" in tokens
    assert "__init__" in tokens
    assert "init" in tokens
    assert "c++" in tokens
    assert {"in", "if", "elif", "else"} <= set(tokens)
    assert "if_elif" in bigrams


def test_bm25_term_frequency_saturates_and_sorts_indices() -> None:
    once = encode_bm25_document("re.sub replaces pattern")
    repeated = encode_bm25_document(" ".join(["re.sub"] * 20) + " replaces pattern")
    assert once.indices == sorted(once.indices)
    assert repeated.indices == sorted(repeated.indices)
    target_indices = set(encode_bm25_query("re.sub").indices)
    once_map = dict(zip(once.indices, once.values, strict=True))
    rep_map = dict(zip(repeated.indices, repeated.values, strict=True))
    assert target_indices <= set(once_map)
    for idx in target_indices:
        assert rep_map[idx] > once_map[idx]
        assert rep_map[idx] < once_map[idx] * 3.0


def test_empty_or_punctuation_only_returns_empty_sparse_vector() -> None:
    assert encode_bm25_document("   ... ---   ").indices == []
    assert encode_bm25_query("   ???   ").indices == []


def test_preserves_dotted_dunder_identifiers_without_garbage_tokens() -> None:
    tokens, _ = tokenize_bm25("Call self.__init__ and __name__.split()")
    token_set = set(tokens)
    assert "self.__init__" in token_set
    assert "init" in token_set
    assert "self.__init" not in token_set
    assert "__name__.split" in token_set
    assert "name" in token_set
    assert "name__.split" not in token_set
