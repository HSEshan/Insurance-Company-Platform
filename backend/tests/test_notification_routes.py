"""Notification endpoints over HTTP: ownership, paging, unread filter and read state.

Requests run the real router and ``notification_service`` against a
``MemoryDB``; the signed-in user comes from a dependency override.
"""

from __future__ import annotations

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
from app.models.notification import Notification
from app.models.user import User
from tests.memory_db import MemoryDB
from tests.test_claim_access import make_user
from tests.test_notification_service import make_note

PREFIX = f"{settings.API_V1_PREFIX}/notifications"


class _UpdateResult:
    def __init__(self, rows: list[Any]) -> None:
        self.rowcount = len(rows)


class NotificationDB(MemoryDB):
    """``MemoryDB`` whose bulk UPDATE result carries ``rowcount`` like a cursor."""

    async def execute(self, stmt: Any) -> Any:
        result = await super().execute(stmt)
        if stmt.is_dml:
            return _UpdateResult(result.all())
        return result


class Harness:
    def __init__(self) -> None:
        self.user: User = make_user(UserRole.customer)
        self.other: User = make_user(UserRole.customer)
        self.db = NotificationDB()

    def note(self, owner: User | None = None, **kw: Any) -> Notification:
        note = make_note((owner or self.user).id, **kw)
        self.db.add(note)
        return note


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


def test_list_returns_only_my_notifications_newest_first(
    client: TestClient, h: Harness
) -> None:
    older = h.note(minutes=1)
    newer = h.note(minutes=5)
    h.note(owner=h.other, minutes=9)
    res = client.get(PREFIX)
    assert res.status_code == 200, res.text
    body = res.json()
    assert [n["id"] for n in body["data"]] == [str(newer.id), str(older.id)]
    assert body["meta"] == {"page": 1, "per_page": 20, "total": 2}


def test_list_pages_and_filters_unread(client: TestClient, h: Harness) -> None:
    for minute in range(3):
        h.note(minutes=minute)
    h.note(minutes=10, is_read=True)
    res = client.get(PREFIX, params={"unread_only": True, "page": 2, "per_page": 2})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["meta"] == {"page": 2, "per_page": 2, "total": 3}
    assert len(body["data"]) == 1
    assert body["data"][0]["is_read"] is False


@pytest.mark.parametrize("params", [{"page": 0}, {"per_page": 101}])
def test_list_validates_paging(client: TestClient, params: dict) -> None:
    assert client.get(PREFIX, params=params).status_code == 422


def test_unread_count(client: TestClient, h: Harness) -> None:
    h.note()
    h.note()
    h.note(is_read=True)
    h.note(owner=h.other)
    res = client.get(f"{PREFIX}/unread-count")
    assert res.status_code == 200
    assert res.json()["data"] == {"unread": 2}


def test_mark_read(client: TestClient, h: Harness) -> None:
    note = h.note()
    res = client.post(f"{PREFIX}/{note.id}/read")
    assert res.status_code == 200, res.text
    assert res.json()["data"]["is_read"] is True
    assert note.is_read is True
    assert h.db.commits == 1


def test_mark_read_of_someone_elses_notification_is_403(
    client: TestClient, h: Harness
) -> None:
    note = h.note(owner=h.other)
    res = client.post(f"{PREFIX}/{note.id}/read")
    assert res.status_code == 403
    assert note.is_read is False
    assert h.db.commits == 0


def test_mark_read_of_unknown_notification_is_404(client: TestClient) -> None:
    res = client.post(f"{PREFIX}/{uuid.uuid4()}/read")
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "NOTIFICATION_NOT_FOUND"


def test_mark_read_rejects_bad_id(client: TestClient) -> None:
    assert client.post(f"{PREFIX}/not-a-uuid/read").status_code == 422


def test_mark_all_read_only_touches_my_unread(client: TestClient, h: Harness) -> None:
    mine = [h.note(), h.note()]
    theirs = h.note(owner=h.other)
    res = client.post(f"{PREFIX}/read-all")
    assert res.status_code == 200, res.text
    assert res.json()["data"] == {"unread": 0}
    assert all(n.is_read for n in mine)
    assert theirs.is_read is False
    assert h.db.commits == 1
    assert client.get(f"{PREFIX}/unread-count").json()["data"] == {"unread": 0}
