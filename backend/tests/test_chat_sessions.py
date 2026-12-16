"""Live-chat sessions: who may chat, session ownership, and mode switching.

``ChatDB`` is ``MemoryDB`` plus the one ORM behaviour the service relies on:
a new ``ChatMessage`` shows up in its session's ``messages`` collection.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from app.core.config import settings
from app.core.exceptions import AppError, ForbiddenError, NotFoundError
from app.models.chat import ChatMessage, ChatSession
from app.models.enums import ChatMessageRole, ChatSessionMode, UserRole
from app.services import chat_service
from tests.memory_db import MemoryDB
from tests.test_claim_access import make_user


class ChatDB(MemoryDB):
    def add(self, obj: Any) -> None:
        super().add(obj)
        if isinstance(obj, ChatMessage):
            for session in self.rows(ChatSession):
                if session.id == obj.session_id and obj not in session.messages:
                    session.messages.append(obj)


def bodies(session: ChatSession) -> list[tuple[ChatMessageRole, str | None]]:
    return [(m.role, m.sender_kind) for m in session.messages]


@pytest.fixture(autouse=True)
def chat_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "CHAT_WIDGET_ENABLED", True)


async def test_visitor_session_starts_in_ai_mode_with_a_welcome() -> None:
    db = ChatDB()
    session = await chat_service.start_session(db, context="landing", actor=None)
    assert session.user_id is None and session.mode == ChatSessionMode.ai
    assert session.context == "landing" and session.agent_name is None
    [welcome] = session.messages
    assert welcome.role == ChatMessageRole.assistant and welcome.sender_kind == "ai"
    assert "virtual assistant" in welcome.body and db.commits == 1


async def test_customer_session_is_owned_and_greets_by_name() -> None:
    customer = make_user(UserRole.customer)
    session = await chat_service.start_session(
        ChatDB(), context="customer_dashboard", actor=customer
    )
    assert session.user_id == customer.id
    assert session.messages[0].body.startswith(f"Hi {customer.first_name}")


@pytest.mark.parametrize(
    "role", [UserRole.agent, UserRole.adjuster, UserRole.manager, UserRole.super_admin]
)
async def test_staff_cannot_use_live_chat(role: UserRole) -> None:
    db = ChatDB()
    with pytest.raises(ForbiddenError) as exc:
        await chat_service.start_session(db, context="landing", actor=make_user(role))
    assert exc.value.code == "CHAT_ROLE_FORBIDDEN" and db.added == []


async def test_disabled_chat_refuses_everything(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "CHAT_WIDGET_ENABLED", False)
    assert chat_service.chat_enabled() is False
    for call in (
        chat_service.start_session(ChatDB(), context="landing", actor=None),
        chat_service.get_session(ChatDB(), uuid.uuid4(), None),
        chat_service.escalate(ChatDB(), uuid.uuid4(), None),
        chat_service.send_message(ChatDB(), uuid.uuid4(), "hi", None),
    ):
        with pytest.raises(ForbiddenError) as exc:
            await call
        assert exc.value.code == "CHAT_DISABLED"


async def test_unknown_session_is_404() -> None:
    with pytest.raises(NotFoundError) as exc:
        await chat_service.get_session(ChatDB(), uuid.uuid4(), None)
    assert exc.value.code == "CHAT_SESSION_NOT_FOUND"


async def test_owned_session_is_private() -> None:
    owner, other = make_user(UserRole.customer), make_user(UserRole.customer)
    db = ChatDB()
    session = await chat_service.start_session(db, context="customer_dashboard", actor=owner)
    assert await chat_service.get_session(db, session.id, owner) is session
    for intruder in (None, other):
        with pytest.raises(ForbiddenError) as exc:
            await chat_service.get_session(db, session.id, intruder)
        assert exc.value.code == "CHAT_SESSION_FORBIDDEN"
    with pytest.raises(ForbiddenError):
        await chat_service.send_message(db, session.id, "hello", other)
    assert len(session.messages) == 1


async def test_escalate_switches_to_the_human_persona_once() -> None:
    db = ChatDB()
    session = await chat_service.start_session(db, context="landing", actor=None)
    await chat_service.escalate(db, session.id, None)
    assert session.mode == ChatSessionMode.human
    assert session.agent_name == chat_service.HUMAN_AGENT_DISPLAY
    assert bodies(session)[1:] == [
        (ChatMessageRole.system, None),
        (ChatMessageRole.assistant, "human"),
    ]
    commits = db.commits
    await chat_service.escalate(db, session.id, None)  # already human: no-op
    assert len(session.messages) == 3 and db.commits == commits


async def test_empty_message_is_refused() -> None:
    db = ChatDB()
    session = await chat_service.start_session(db, context="landing", actor=None)
    with pytest.raises(AppError) as exc:
        await chat_service.send_message(db, session.id, "   ", None)
    assert exc.value.code == "CHAT_EMPTY_MESSAGE" and len(session.messages) == 1


async def test_ai_answers_and_strips_the_message() -> None:
    db = ChatDB()
    session = await chat_service.start_session(db, context="landing", actor=None)
    _, user_msg, reply = await chat_service.send_message(
        db, session.id, "  how do I file a claim?  ", None
    )
    assert user_msg.body == "how do I file a claim?" and user_msg.role == ChatMessageRole.user
    assert reply.sender_kind == "ai" and "adjuster" in reply.body.lower()
    assert session.mode == ChatSessionMode.ai


async def test_escalation_phrase_hands_off_then_return_phrase_comes_back() -> None:
    customer = make_user(UserRole.customer)
    db = ChatDB()
    session = await chat_service.start_session(
        db, context="customer_dashboard", actor=customer
    )

    _, _, reply = await chat_service.send_message(
        db, session.id, "I want to talk to a human", customer
    )
    assert session.mode == ChatSessionMode.human and reply.sender_kind == "human"
    assert any(m.role == ChatMessageRole.system for m in session.messages)

    _, _, reply = await chat_service.send_message(db, session.id, "billing question", customer)
    assert reply.sender_kind == "human" and "premium schedule" in reply.body

    _, _, reply = await chat_service.send_message(
        db, session.id, "go back to the assistant", customer
    )
    assert session.mode == ChatSessionMode.ai and session.agent_name is None
    assert reply.sender_kind == "ai"
    system = [m.body for m in session.messages if m.role == ChatMessageRole.system]
    assert system == [
        chat_service.escalation_system_message(),
        chat_service.return_to_ai_system_message(),
    ]


@pytest.mark.parametrize(
    ("text", "needle"),
    [
        ("hello", "How can I help"),
        ("my claim status", "adjuster will post notes"),
        ("I need a quote", "rated premium"),
        ("what coverage do you have", "rated premium"),
        ("how does the demo work", "return to assistant"),
        ("where is my policy", "won't invent policy numbers"),
        ("blorp", "Could you share a"),
    ],
)
def test_human_persona_replies_by_intent(text: str, needle: str) -> None:
    assert needle in chat_service.human_reply(text, authenticated=True)


@pytest.mark.parametrize(
    ("text", "customer", "needle"),
    [
        ("good morning", False, "Ask me about quotes"),
        ("pricing please", False, "Register or use a demo"),
        ("coverage types?", False, "auto, home, and life"),
        ("file a claim", True, "Claims → File a claim and select"),
        ("billing", True, "premium schedule"),
        ("billing", False, "Billing uses premium schedules"),
        ("my policy", True, "Your Policies page"),
        ("my policy", False, "quote → bind → active"),
        ("demo logins", False, "one-click demo logins"),
        ("asdf", False, "I'm not sure I follow"),
    ],
)
def test_assistant_replies_by_intent(text: str, customer: bool, needle: str) -> None:
    reply = chat_service.ai_reply(text, context=None, authenticated=customer)
    assert needle in reply, chat_service.match_intent(text)


async def test_handoff_order_and_lock() -> None:
    from unittest.mock import AsyncMock

    db = ChatDB()
    session = await chat_service.start_session(db, context="landing", actor=None)
    db.scalar = AsyncMock(wraps=db.scalar)
    await chat_service.send_message(db, session.id, "live agent", None)
    assert "FOR UPDATE" in str(db.scalar.await_args_list[0].args[0])
    user, system, reply = session.messages[-3:]
    assert user.created_at < system.created_at < reply.created_at
    db.scalar.reset_mock()
    await chat_service.escalate(db, session.id, None)
    assert "FOR UPDATE" in str(db.scalar.await_args_list[0].args[0])
