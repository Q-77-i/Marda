"""readiness 的检索资产检查（P5-J9）：题库 / Qdrant / embedding 三样都要能用。"""

from __future__ import annotations

import sqlite3
from types import SimpleNamespace

import pytest

from app import service as service_module
from app.service import _assets_ready


def _settings(tmp_path, **kwargs):
    return SimpleNamespace(
        db_path=tmp_path / "marda.sqlite3",
        qdrant_url="http://qdrant:6333",
        embedding_url="http://embedding:8091",
        **kwargs,
    )


async def test_题库文件不存在时失败(tmp_path):
    with pytest.raises(RuntimeError, match="题库文件不存在"):
        await _assets_ready(_settings(tmp_path))


async def test_题库缺_questions_表时失败(tmp_path):
    with sqlite3.connect(tmp_path / "marda.sqlite3") as conn:
        conn.execute("CREATE TABLE users (id TEXT)")
    with pytest.raises(sqlite3.OperationalError):
        await _assets_ready(_settings(tmp_path))


async def test_题库与检索服务都可用时通过(tmp_path, monkeypatch):
    with sqlite3.connect(tmp_path / "marda.sqlite3") as conn:
        conn.execute("CREATE TABLE questions (id TEXT)")
        conn.execute("INSERT INTO questions VALUES ('q1')")

    class _Response:
        status_code = 200

    class _Client:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url):
            assert url.endswith("/healthz")
            return _Response()

    monkeypatch.setattr(service_module.httpx, "AsyncClient", _Client)
    await _assets_ready(_settings(tmp_path))
