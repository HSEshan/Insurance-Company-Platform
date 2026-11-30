"""LIKE/ILIKE filters built from user input match wildcards literally."""

from __future__ import annotations

from sqlalchemy.dialects import postgresql

from app.core.text_search import LIKE_ESCAPE, escape_like
from app.services.audit_service import _filters
from app.services.customer_service import search_condition

BS = "\\"


def _sql(clause) -> str:
    return str(clause.compile(dialect=postgresql.dialect()))


def test_escape_like_escapes_wildcards_and_escape_char() -> None:
    assert LIKE_ESCAPE == BS
    assert escape_like("claim.approved") == "claim.approved"
    assert escape_like("100%") == f"100{BS}%"
    assert escape_like("a_b") == f"a{BS}_b"
    assert escape_like(f"a{BS}b") == f"a{BS}{BS}b"
    # The escape char is doubled first so the added escapes are not re-escaped.
    assert escape_like(f"{BS}%_") == f"{BS}{BS}{BS}%{BS}_"


def test_audit_action_filter_is_escaped_prefix_match() -> None:
    (condition,) = _filters(action="claim_%")
    assert condition.right.value == f"claim{BS}_{BS}%%"
    assert condition.modifiers["escape"] == BS
    sql = _sql(condition)
    assert "ILIKE" in sql
    assert "ESCAPE" in sql


def test_audit_action_filter_keeps_plain_prefix() -> None:
    (condition,) = _filters(action="claim.")
    assert condition.right.value == "claim.%"
    assert condition.modifiers["escape"] == BS


def test_customer_search_is_escaped_substring_match() -> None:
    condition = search_condition("Jo_n%")
    clauses = list(condition.clauses)
    assert len(clauses) == 3
    for clause in clauses:
        # Lowercased, wildcards escaped, wrapped for substring matching.
        assert clause.right.value == f"%jo{BS}_n{BS}%%"
        assert clause.modifiers["escape"] == BS
    sql = _sql(condition)
    assert "lower(users.first_name)" in sql
    assert "lower(users.email)" in sql
    assert sql.count("ESCAPE") == 3
