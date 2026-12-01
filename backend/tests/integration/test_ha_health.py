"""J6-A：readiness 与实例标识。

readiness 只查业务库 + checkpoint 库；Redis 挂了仍应 ready（缓存/协调故障降级，
不是「整个 API 不能服务」）。
"""

from __future__ import annotations

from app import db


async def test_readyz_正常时200(client):
    response = await client.get("/readyz")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


async def test_healthz_带实例标识(client):
    """多实例演练靠这个头证明请求落到了不同实例；它是诊断信息，不是契约。"""
    response = await client.get("/healthz")
    assert response.headers["x-marda-instance"]
    assert ":" in response.headers["x-marda-instance"]


async def test_readyz_业务库不可用时503(client, monkeypatch):
    def _boom(target):
        raise RuntimeError("db down")

    monkeypatch.setattr(db, "ping", _boom)
    response = await client.get("/readyz")
    assert response.status_code == 503
    assert response.json() == {"status": "unready"}


async def test_readyz_资产检查失败时503(client, monkeypatch):
    """HA api 打开 READINESS_CHECK_ASSETS：检索资产不可用时不能报 ready。"""
    from app import service as service_module
    from app.main import app as fastapi_app

    async def _boom(settings):
        raise RuntimeError("qdrant down")

    monkeypatch.setattr(service_module, "_assets_ready", _boom)
    monkeypatch.setattr(
        fastapi_app.state.service._settings, "readiness_check_assets", True
    )

    response = await client.get("/readyz")
    assert response.status_code == 503
    assert response.json() == {"status": "unready"}
