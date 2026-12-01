"""富化断点续跑（P5-J9）：已完成的付费调用必须在崩溃前落盘。

原实现整批 gather 结束才写 questions_enriched.json；Ctrl-C / OOM 会把本轮
所有已完成的 key_points/follow_ups 丢掉（token 已经计费）。
"""

from __future__ import annotations

import asyncio
import json

import enrich
import pytest
from types import SimpleNamespace


def _question(question_id: str) -> dict:
    return {
        "question_id": question_id,
        "question": "题干？",
        "answer": "参考答案。",
        "domain": "rag",
        "topic": "检索",
        "difficulty": "L1",
        "status": "enabled",
    }


def test_异常退出前已完成的题已落盘(tmp_path, monkeypatch):
    out = tmp_path / "enriched.json"
    monkeypatch.setattr(enrich, "AsyncOpenAI", lambda **kwargs: object())
    monkeypatch.setattr(
        enrich,
        "get_settings",
        lambda: SimpleNamespace(
            deepseek_api_key="test",
            deepseek_base_url="http://invalid",
            deepseek_model="deepseek-flash",
        ),
    )

    async def fake_call(client, model, question):
        if question["question_id"] == "q3":
            raise KeyboardInterrupt
        return enrich.Enrichment(
            key_points=["要点一", "要点二", "要点三"],
            follow_ups=["追问一", "追问二", "追问三"],
        ), 1, 1

    monkeypatch.setattr(enrich, "_call", fake_call)

    with pytest.raises(KeyboardInterrupt):
        asyncio.run(
            enrich.enrich_all(
                [_question("q1"), _question("q2"), _question("q3")],
                out,
                concurrency=1,
                limit=None,
            )
        )

    saved = json.loads(out.read_text(encoding="utf-8"))
    by_id = {q["question_id"]: q for q in saved["questions"]}
    assert by_id["q1"]["key_points"] == ["要点一", "要点二", "要点三"]
    assert by_id["q2"]["follow_ups"] == ["追问一", "追问二", "追问三"]
    assert "key_points" not in by_id["q3"]
    assert saved["meta"]["enriched"] == 2
