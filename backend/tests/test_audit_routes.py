"""Audit log endpoints over HTTP: role gate, filters, paging and CSV export.

The session fake records the statements the real ``audit_service`` builds, so
the tests can check that query-string filters reach the SQL without a database.
"""

from __future__ import annotations

import csv
import io
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.api.deps import get_current_user
from app.core.config import settings
from app.core.database import get_db
from app.main import app
from app.models.enums import UserRole
from tests.test_audit_forensics import _entry
from tests.test_claim_access import make_user

PREFIX = f"{settings.API_V1_PREFIX}/audit"


class _Result:
    def __init__(self, rows: list[tuple]) -> None:
        self.rows = rows

    def all(self) -> list[tuple]:
        return self.rows


class RecordingSession:
    def __init__(self, rows: list[tuple], total: int) -> None:
        self.rows = rows
        self.total = total
        self.statements: list[Any] = []

    async def scalar(self, stmt: Any) -> int:
        self.statements.append(stmt)
        return self.total

    async def execute(self, stmt: Any) -> _Result:
        self.statements.append(stmt)
        return _Result(self.rows)

    def sql(self, index: int) -> tuple[str, dict[str, Any]]:
        compiled = self.statements[index].compile()
        return str(compiled), dict(compiled.params)


class Harness:
    def __init__(self) -> None:
        entry = _entry(action="claim.approved")
        self.entry = entry
        self.db = RecordingSession([(entry, "boss@example.com", "Bo", "Ss")], total=7)
        self.user = make_user(UserRole.manager)


@pytest.fixture
def h() -> Iterator[Harness]:
    harness = Harness()

    async def _db():
        yield harness.db

    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[get_current_user] = lambda: harness.user
    yield harness
    app.dependency_overrides.clear()


@pytest.fixture
def client(h: Harness) -> TestClient:
    return TestClient(app)


@pytest.mark.parametrize("role", [UserRole.manager, UserRole.super_admin])
def test_list_returns_entries_with_paging_meta(
    client: TestClient, h: Harness, role: UserRole
) -> None:
    h.user = make_user(role)
    res = client.get(PREFIX, params={"page": 2, "per_page": 5})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["meta"] == {"page": 2, "per_page": 5, "total": 7}
    [item] = body["data"]
    assert item["id"] == str(h.entry.id)
    assert item["actor_email"] == "boss@example.com"
    assert item["actor_name"] == "Bo Ss"
    assert item["ip_address"] == "203.0.113.7"
    sql, params = h.db.sql(1)
    assert "OFFSET" in sql and "LIMIT" in sql
    assert 5 in params.values()  # page 2 of 5 -> offset 5, limit 5


@pytest.mark.parametrize(
    "role", [UserRole.customer, UserRole.agent, UserRole.adjuster]
)
def test_list_is_manager_and_up(client: TestClient, h: Harness, role: UserRole) -> None:
    h.user = make_user(role)
    res = client.get(PREFIX)
    assert res.status_code == 403
    assert res.json()["success"] is False
    assert h.db.statements == []


def test_list_passes_filters_to_both_queries(client: TestClient, h: Harness) -> None:
    entity_id = uuid.uuid4()
    actor_id = uuid.uuid4()
    res = client.get(
        PREFIX,
        params={
            "entity_type": "claim",
            "entity_id": str(entity_id),
            "actor_id": str(actor_id),
            "action": "claim",
            "date_from": "2026-12-01T00:00:00Z",
            "date_to": "2026-12-31T00:00:00Z",
        },
    )
    assert res.status_code == 200, res.text
    for index in (0, 1):  # count query, then the page query
        sql, params = h.db.sql(index)
        assert "audit_logs.entity_type" in sql
        assert "audit_logs.entity_id" in sql
        assert "audit_logs.actor_id" in sql
        assert "audit_logs.created_at >=" in sql
        assert "audit_logs.created_at <=" in sql
        values = list(params.values())
        assert "claim" in values
        assert entity_id in values and actor_id in values


@pytest.mark.parametrize(
    "params",
    [{"page": 0}, {"per_page": 0}, {"per_page": 201}, {"entity_id": "nope"}],
)
def test_list_validates_query_params(client: TestClient, params: dict) -> None:
    assert client.get(PREFIX, params=params).status_code == 422


def test_export_streams_csv_attachment(client: TestClient, h: Harness) -> None:
    res = client.get(f"{PREFIX}/export", params={"entity_type": "claim"})
    assert res.status_code == 200, res.text
    assert res.headers["content-type"].startswith("text/csv")
    assert (
        res.headers["content-disposition"]
        == 'attachment; filename="audit-log-export.csv"'
    )
    rows = list(csv.reader(io.StringIO(res.text)))
    assert rows[0][0] == "id"
    assert rows[1][0] == str(h.entry.id)
    assert len(rows) == 2
    sql, params = h.db.sql(0)
    assert "audit_logs.entity_type" in sql and "claim" in params.values()
    assert 10_000 in params.values()  # export is capped


def test_export_is_manager_and_up(client: TestClient, h: Harness) -> None:
    h.user = make_user(UserRole.agent)
    res = client.get(f"{PREFIX}/export")
    assert res.status_code == 403
    assert h.db.statements == []
