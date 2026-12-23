"""``/api/v1/chat`` routes: envelopes, anonymous vs signed-in callers, error mapping.

The routes run through FastAPI with ``get_db`` and ``get_optional_user``
overridden. The session store is ``ChatDB`` (``MemoryDB`` plus the
messages-collection behaviour), with timestamps stamped on add the way the
database would, so the real ``chat_service`` runs behind the routes.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.api.deps import get_optional_user
from app.core.config import settings
from app.core.database import get_db
from app.main import app
from app.models.chat import ChatSession
from app.models.enums import ChatMessageRole, ChatSessionMode, UserRole
from app.models.user import User
from tests.test_chat_sessions import ChatDB
from tests.test_claim_access import make_user

PREFIX = "/api/v1/chat"


class StampedChatDB(ChatDB):
    """Gives new rows a ``created_at`` the way the database default would."""

    def add(self, obj: Any) -> None:
        if hasattr(type(obj), "created_at") and getattr(obj, "created_at", None) is None:
            obj.created_at = datetime.now(UTC)
        super().add(obj)


@pytest.fixture(autouse=True)
def chat_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "CHAT_WIDGET_ENABLED", True)


@pytest.fixture
def db() -> StampedChatDB:
    return StampedChatDB()


@pytest.fixture
def client(db: StampedChatDB):
    async def _db():
        yield db

    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[get_optional_user] = lambda: None
    yield TestClient(app)
    app.dependency_overrides.clear()


def _as(user: User | None) -> None:
    app.dependency_overrides[get_optional_user] = lambda: user


def _start(client: TestClient, **body: Any) -> dict:
    res = client.post(f"{PREFIX}/sessions", json=body)
    assert res.status_code == 200, res.text
    return res.json()


def test_visitor_starts_a_session_in_the_envelope(client, db) -> None:
    payload = _start(client)
    assert payload["success"] is True and payload["error"] is None
    data = payload["data"]
    assert data["mode"] == ChatSessionMode.ai.value
    assert data["context"] == "landing" and data["user_id"] is None
    assert data["agent_name"] is None
    [welcome] = data["messages"]
    assert welcome["role"] == ChatMessageRole.assistant.value
    assert welcome["sender_kind"] == "ai"
    [stored] = db.rows(ChatSession)
    assert data["id"] == str(stored.id)


def test_signed_in_customer_owns_the_session(client) -> None:
    customer = make_user(UserRole.customer)
    _as(customer)
    data = _start(client, context="customer_dashboard")["data"]
    assert data["user_id"] == str(customer.id)
    assert data["context"] == "customer_dashboard"


def test_unknown_context_is_a_422(client, db) -> None:
    res = client.post(f"{PREFIX}/sessions", json={"context": "admin"})
    assert res.status_code == 422
    assert res.json()["success"] is False and db.rows(ChatSession) == []


def test_staff_get_the_service_403_in_the_envelope(client, db) -> None:
    _as(make_user(UserRole.agent))
    res = client.post(f"{PREFIX}/sessions", json={})
    assert res.status_code == 403
    body = res.json()
    assert body["success"] is False and body["error"]["code"] == "CHAT_ROLE_FORBIDDEN"
    assert db.rows(ChatSession) == []


def test_disabled_widget_refuses_every_route(client, monkeypatch) -> None:
    session_id = _start(client)["data"]["id"]
    monkeypatch.setattr(settings, "CHAT_WIDGET_ENABLED", False)
    for method, path, body in (
        ("post", "/sessions", {}),
        ("get", f"/sessions/{session_id}", None),
        ("post", f"/sessions/{session_id}/messages", {"body": "hi"}),
        ("post", f"/sessions/{session_id}/escalate", None),
    ):
        res = client.request(method, f"{PREFIX}{path}", json=body)
        assert res.status_code == 403, path
        assert res.json()["error"]["code"] == "CHAT_DISABLED"


def test_read_session_returns_the_transcript(client) -> None:
    session_id = _start(client)["data"]["id"]
    client.post(f"{PREFIX}/sessions/{session_id}/messages", json={"body": "hello"})
    res = client.get(f"{PREFIX}/sessions/{session_id}")
    assert res.status_code == 200
    roles = [m["role"] for m in res.json()["data"]["messages"]]
    assert roles == ["assistant", "user", "assistant"]


def test_read_unknown_session_is_404(client) -> None:
    res = client.get(f"{PREFIX}/sessions/{uuid.uuid4()}")
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "CHAT_SESSION_NOT_FOUND"


def test_read_session_id_must_be_a_uuid(client) -> None:
    assert client.get(f"{PREFIX}/sessions/not-a-uuid").status_code == 422


def test_another_customers_session_is_forbidden(client) -> None:
    _as(make_user(UserRole.customer))
    session_id = _start(client, context="customer_dashboard")["data"]["id"]
    for intruder in (None, make_user(UserRole.customer)):
        _as(intruder)
        res = client.get(f"{PREFIX}/sessions/{session_id}")
        assert res.status_code == 403
        assert res.json()["error"]["code"] == "CHAT_SESSION_FORBIDDEN"


def test_post_message_returns_message_reply_and_session(client) -> None:
    session_id = _start(client)["data"]["id"]
    res = client.post(
        f"{PREFIX}/sessions/{session_id}/messages",
        json={"body": "  how do I file a claim?  "},
    )
    assert res.status_code == 200, res.text
    data = res.json()["data"]
    assert data["user_message"]["body"] == "how do I file a claim?"
    assert data["user_message"]["role"] == "user"
    assert data["reply"]["role"] == "assistant" and data["reply"]["sender_kind"] == "ai"
    ids = [m["id"] for m in data["session"]["messages"]]
    assert ids[-2:] == [data["user_message"]["id"], data["reply"]["id"]]


@pytest.mark.parametrize("body", [{"body": ""}, {"body": "a\x00b"}, {"body": "x" * 2001}, {}])
def test_post_message_validates_the_body(client, body) -> None:
    session_id = _start(client)["data"]["id"]
    res = client.post(f"{PREFIX}/sessions/{session_id}/messages", json=body)
    assert res.status_code == 422


def test_whitespace_only_message_is_the_service_400(client) -> None:
    session_id = _start(client)["data"]["id"]
    res = client.post(f"{PREFIX}/sessions/{session_id}/messages", json={"body": "   "})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "CHAT_EMPTY_MESSAGE"


def test_post_message_to_unknown_session_is_404(client) -> None:
    res = client.post(f"{PREFIX}/sessions/{uuid.uuid4()}/messages", json={"body": "hi"})
    assert res.status_code == 404


def test_escalate_switches_to_the_human_persona(client) -> None:
    session_id = _start(client)["data"]["id"]
    res = client.post(f"{PREFIX}/sessions/{session_id}/escalate")
    assert res.status_code == 200
    data = res.json()["data"]
    assert data["mode"] == ChatSessionMode.human.value
    assert data["agent_name"]
    assert [m["role"] for m in data["messages"]] == ["assistant", "system", "assistant"]


def test_escalate_unknown_session_is_404(client) -> None:
    res = client.post(f"{PREFIX}/sessions/{uuid.uuid4()}/escalate")
    assert res.status_code == 404
