"""AI-168: web results are scored for relevance before they reach the answer."""

from __future__ import annotations

import logging

import pytest

from app.services import rag_service, strict_web_service


def _result(title: str, url: str, content: str) -> rag_service.WebResult:
    return rag_service.WebResult(title=title, url=url, content=content)


def test_relevant_results_are_kept() -> None:
    results = [
        _result("Pointers in C++", "https://example.com/pointers", "A pointer holds an address."),
        _result("C++ references", "https://example.com/refs", "A reference is an alias."),
    ]

    kept = rag_service.filter_relevant_web_results(
        "What is a C++ pointer?",
        results,
        threshold=0.35,
        score_fn=lambda _q, _text: 0.9,
    )

    assert kept == results


def test_irrelevant_results_are_dropped_and_logged(caplog) -> None:
    caplog.set_level(logging.INFO)
    question = "secret-question-should-not-be-logged"
    results = [
        _result("Pointers in C++", "https://example.com/pointers", "A pointer holds an address."),
        _result("Best pizza in Hanoi", "https://example.com/pizza", "Cheese and dough."),
    ]

    def score(_question: str, text: str) -> float:
        return 0.9 if "pointer" in text.lower() else 0.05

    kept = rag_service.filter_relevant_web_results(
        question, results, threshold=0.35, score_fn=score
    )

    assert len(kept) == 1
    assert kept[0].url == "https://example.com/pointers"
    assert "Dropped 1 of 2 web results" in caplog.text
    assert question not in caplog.text
    assert "pizza" not in caplog.text.lower()


def test_all_dropped_returns_empty_list() -> None:
    results = [_result("Best pizza", "https://example.com/pizza", "Cheese and dough.")]

    kept = rag_service.filter_relevant_web_results(
        "What is a C++ pointer?", results, threshold=0.35, score_fn=lambda _q, _t: 0.01
    )

    assert kept == []


def test_zero_threshold_disables_the_filter() -> None:
    results = [_result("Best pizza", "https://example.com/pizza", "Cheese and dough.")]

    kept = rag_service.filter_relevant_web_results(
        "What is a C++ pointer?", results, threshold=0, score_fn=lambda _q, _t: 0.0
    )

    assert kept == results


def test_scorer_failure_keeps_the_result() -> None:
    results = [_result("Pointers", "https://example.com/p", "Address.")]

    def broken(_question: str, _text: str) -> float:
        raise RuntimeError("model unavailable")

    kept = rag_service.filter_relevant_web_results(
        "What is a pointer?", results, threshold=0.35, score_fn=broken
    )

    assert kept == results


def test_threshold_comes_from_settings(monkeypatch) -> None:
    monkeypatch.setattr(rag_service.settings, "web_relevance_threshold", 0.8)
    results = [_result("Pointers", "https://example.com/p", "Address.")]

    kept = rag_service.filter_relevant_web_results(
        "What is a pointer?", results, score_fn=lambda _q, _t: 0.5
    )

    assert kept == []


def test_cold_cross_encoder_is_not_loaded_inside_the_request(monkeypatch) -> None:
    """A cold model must not be loaded on the answer path (AI-168)."""

    from app.services import reranker_service

    monkeypatch.setattr(reranker_service, "is_ready", lambda: False)

    def must_not_score(_question: str, _text: str) -> float:
        raise AssertionError("the Cross Encoder must not be invoked while cold")

    monkeypatch.setattr(reranker_service, "score_text_pair", must_not_score)
    results = [_result("Pointers", "https://example.com/p", "Address.")]

    kept = rag_service.filter_relevant_web_results("What is a pointer?", results)

    assert kept == results


def test_warm_cross_encoder_scores_without_an_injected_scorer(monkeypatch) -> None:
    from app.services import reranker_service

    monkeypatch.setattr(reranker_service, "is_ready", lambda: True)
    monkeypatch.setattr(reranker_service, "score_text_pair", lambda _q, _t: 0.9)
    results = [_result("Pointers", "https://example.com/p", "Address.")]

    kept = rag_service.filter_relevant_web_results(
        "What is a pointer?", results, threshold=0.35
    )

    assert kept == results


def test_strict_search_drops_off_topic_fetched_pages() -> None:
    def search(_query, **_kwargs):
        return [
            _result("Pointers in C++", "https://8.8.8.8/pointers", "snippet"),
            _result("Best pizza", "https://8.8.8.8/pizza", "snippet"),
        ]

    def fetch(url: str) -> str:
        return "A pointer holds an address." if "pointers" in url else "Cheese and dough."

    def score(_question: str, text: str) -> float:
        return 0.9 if "pointer" in text.lower() else 0.02

    evidence = strict_web_service.search_web_evidence(
        "What is a C++ pointer?",
        search_fn=search,
        fetch_fn=fetch,
        relevance_score_fn=score,
    )

    assert len(evidence) == 1
    assert evidence[0].url == "https://8.8.8.8/pointers"
    assert evidence[0].source_id == "W1"


def test_strict_search_raises_when_every_page_is_off_topic() -> None:
    def search(_query, **_kwargs):
        return [_result("Best pizza", "https://8.8.8.8/pizza", "snippet")]

    with pytest.raises(strict_web_service.WebEvidenceError):
        strict_web_service.search_web_evidence(
            "What is a C++ pointer?",
            search_fn=search,
            fetch_fn=lambda _url: "Cheese and dough.",
            relevance_score_fn=lambda _q, _t: 0.01,
        )
