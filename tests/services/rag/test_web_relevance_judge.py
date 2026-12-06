"""AI-168: an LLM judge decides which web results may reach the answer."""

from __future__ import annotations

import asyncio
import logging

from app.services import rag_service, web_relevance_service


def _result(title: str, url: str, content: str) -> rag_service.WebResult:
    return rag_service.WebResult(title=title, url=url, content=content)


POINTER = _result("Con trỏ trong C++", "https://example.com/ptr", "Con trỏ lưu địa chỉ.")
MOUSE = _result("Con trỏ chuột bị mất", "https://example.com/mouse", "Cách hiện lại con trỏ.")
DOG = _result("Pointer (dog breed)", "https://example.com/dog", "A gundog breed.")

QUESTION = "Con trỏ trong C++ là gì?"


def test_judge_keeps_only_the_pages_it_names() -> None:
    async def judge(_question: str, _results) -> list[str]:
        return ["S1"]

    kept = asyncio.run(
        web_relevance_service.judge_web_results(QUESTION, [POINTER, MOUSE, DOG], judge_fn=judge)
    )

    assert kept == [POINTER]


def test_judge_can_drop_everything() -> None:
    async def judge(_question: str, _results) -> list[str]:
        return []

    kept = asyncio.run(
        web_relevance_service.judge_web_results(QUESTION, [MOUSE, DOG], judge_fn=judge)
    )

    assert kept == []


def test_judge_failure_keeps_every_result() -> None:
    async def broken(_question: str, _results):
        raise TimeoutError("judge timed out")

    kept = asyncio.run(
        web_relevance_service.judge_web_results(QUESTION, [POINTER, MOUSE], judge_fn=broken)
    )

    assert kept == [POINTER, MOUSE]


def test_disabled_judge_falls_back_to_the_cross_encoder(monkeypatch) -> None:
    monkeypatch.setattr(web_relevance_service.settings, "web_relevance_judge_enabled", False)
    monkeypatch.setattr(rag_service, "filter_relevant_web_results", lambda q, r, **kw: [r[0]])

    async def must_not_call(_question: str, _results):
        raise AssertionError("the judge must not run when it is disabled")

    kept = asyncio.run(
        web_relevance_service.judge_web_results(QUESTION, [POINTER, MOUSE], judge_fn=must_not_call)
    )

    assert kept == [POINTER]


def test_empty_results_skip_the_judge() -> None:
    async def must_not_call(_question: str, _results):
        raise AssertionError("no candidates means no judge call")

    kept = asyncio.run(web_relevance_service.judge_web_results("q", [], judge_fn=must_not_call))

    assert kept == []


def test_dropped_count_is_logged_without_page_text(caplog) -> None:
    caplog.set_level(logging.INFO)

    async def judge(_question: str, _results) -> list[str]:
        return ["S1"]

    asyncio.run(web_relevance_service.judge_web_results(QUESTION, [POINTER, DOG], judge_fn=judge))

    assert "dropped 1 of 2 results" in caplog.text
    assert "dog breed" not in caplog.text.lower()


def test_unknown_ids_are_ignored_when_parsing() -> None:
    assert web_relevance_service._parse_relevant_ids('{"relevant": ["S1", "S9"]}', 2) == ["S1"]


def test_code_fenced_reply_is_parsed() -> None:
    raw = '```json\n{"relevant": ["S2"]}\n```'

    assert web_relevance_service._parse_relevant_ids(raw, 2) == ["S2"]


def test_unparseable_reply_returns_none() -> None:
    assert web_relevance_service._parse_relevant_ids("I think S1 is good.", 2) is None
    assert web_relevance_service._parse_relevant_ids('{"kept": ["S1"]}', 2) is None


def test_candidates_are_labelled_and_truncated() -> None:
    long_page = _result("T", "https://example.com/x", "word " * 500)

    block = web_relevance_service._build_candidates([POINTER, long_page])

    assert block.startswith("S1\nTitle: Con trỏ trong C++")
    assert "S2\nTitle: T" in block
    assert len(block) < 2000
