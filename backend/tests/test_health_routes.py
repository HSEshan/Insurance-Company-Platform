"""Liveness and readiness probes over HTTP.

``/ready`` is driven with fake DB/Redis dependencies and a patched storage
check, so every combination of healthy and failing backends can be shown.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.core import storage
from app.core.config import settings
from app.core.database import get_db
from app.core.redis_client import get_redis
from app.main import app

PREFIX = settings.API_V1_PREFIX


class Backends:
    def __init__(self) -> None:
        self.db_ok = True
        self.redis_ok = True
        self.storage_ok = True
        self.queries: list[str] = []

    async def execute(self, stmt: Any) -> None:
        self.queries.append(str(stmt))
        if not self.db_ok:
            raise ConnectionError("db down")

    async def ping(self) -> bool:
        if not self.redis_ok:
            raise ConnectionError("redis down")
        return True


@pytest.fixture
def b(monkeypatch: pytest.MonkeyPatch) -> Iterator[Backends]:
    backends = Backends()

    async def _db():
        yield backends

    async def _redis():
        return backends

    async def _storage() -> bool:
        return backends.storage_ok

    monkeypatch.setattr(storage, "check_connection", _storage)
    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[get_redis] = _redis
    yield backends
    app.dependency_overrides.clear()


@pytest.fixture
def client(b: Backends) -> TestClient:
    return TestClient(app)


def test_health_is_ok_without_touching_backends() -> None:
    res = TestClient(app).get(f"{PREFIX}/health")
    assert res.status_code == 200
    assert res.json() == {
        "success": True,
        "data": {"status": "ok"},
        "meta": None,
        "error": None,
    }


def test_ready_when_everything_is_up(client: TestClient, b: Backends) -> None:
    res = client.get(f"{PREFIX}/ready")
    assert res.status_code == 200
    assert res.json()["data"] == {
        "status": "ok",
        "db": "ok",
        "redis": "ok",
        "storage": "ok",
    }
    assert b.queries == ["SELECT 1"]


@pytest.mark.parametrize(
    ("down", "expected"),
    [
        ("db_ok", {"db": "error", "redis": "ok", "storage": "ok"}),
        ("redis_ok", {"db": "ok", "redis": "error", "storage": "ok"}),
        ("storage_ok", {"db": "ok", "redis": "ok", "storage": "error"}),
    ],
)
def test_ready_reports_each_failing_backend(
    client: TestClient, b: Backends, down: str, expected: dict
) -> None:
    setattr(b, down, False)
    res = client.get(f"{PREFIX}/ready")
    assert res.status_code == 200
    assert res.json()["data"] == {"status": "degraded", **expected}


def test_ready_when_everything_is_down(client: TestClient, b: Backends) -> None:
    b.db_ok = b.redis_ok = b.storage_ok = False
    data = client.get(f"{PREFIX}/ready").json()["data"]
    assert data == {"status": "degraded", "db": "error", "redis": "error", "storage": "error"}
