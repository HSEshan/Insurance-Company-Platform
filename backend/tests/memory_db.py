"""A tiny in-memory stand-in for ``AsyncSession`` that actually evaluates queries.

The other service tests answer ``scalar`` from a queue, which is fine for one
lookup but cannot tell whether a ``WHERE`` clause or a bulk ``UPDATE`` hits the
right rows. ``MemoryDB`` keeps real model instances per table and interprets the
small subset of SQLAlchemy the services use: ``select(Model)``,
``select(func.count()).select_from(Model)``, ``select(Model.column)``, ``WHERE``
built from ``==``, ``in_``, ``is_`` and ``like`` joined by ``AND``, ``ORDER BY`` on plain
columns, ``OFFSET``/``LIMIT`` and ``update(Model).where(...).values(...)``.
Anything else raises ``NotImplementedError`` so a test cannot pass by accident.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import Table
from sqlalchemy.sql import operators
from sqlalchemy.sql.dml import Update
from sqlalchemy.sql.elements import (
    BinaryExpression,
    BindParameter,
    BooleanClauseList,
    False_,
    Null,
    True_,
    UnaryExpression,
)
from sqlalchemy.sql.functions import count as sql_count
from sqlalchemy.sql.schema import Column
from sqlalchemy.sql.selectable import Select

from app.models.base import Base


def _literal(expr: Any) -> Any:
    if isinstance(expr, BindParameter):
        return expr.effective_value
    if isinstance(expr, True_):
        return True
    if isinstance(expr, False_):
        return False
    if isinstance(expr, Null):
        return None
    raise NotImplementedError(f"Unsupported literal: {expr!r}")


def _like(value: str, pattern: str) -> bool:
    """SQL ``LIKE`` without an ESCAPE clause: ``%`` is any run, ``_`` one character."""
    regex = "".join(
        ".*" if c == "%" else "." if c == "_" else re.escape(c) for c in pattern
    )
    return re.fullmatch(regex, value, flags=re.DOTALL) is not None


def _matches(row: object, clause: Any) -> bool:
    if clause is None:
        return True
    if isinstance(clause, BooleanClauseList):
        if clause.operator is operators.or_:
            return any(_matches(row, c) for c in clause.clauses)
        if clause.operator is not operators.and_:
            raise NotImplementedError("Only AND-joined WHERE clauses are supported.")
        return all(_matches(row, c) for c in clause.clauses)
    if isinstance(clause, BinaryExpression) and isinstance(clause.left, Column):
        value = getattr(row, clause.left.key)
        right = _literal(clause.right)
        op = clause.operator
        if op is operators.eq:
            return bool(value == right)
        if op is operators.ne:
            return bool(value != right)
        if op is operators.in_op:
            return value in right
        if op is operators.is_:
            return value is right
        if op is operators.lt:
            return bool(value < right)
        if op is operators.le:
            return bool(value <= right)
        if op is operators.gt:
            return bool(value > right)
        if op is operators.ge:
            return bool(value >= right)
        if op is operators.like_op:
            return value is not None and _like(str(value), str(right))
    raise NotImplementedError(f"Unsupported WHERE clause: {clause!r}")


class _Result:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows
        # Like CursorResult.rowcount for UPDATE: the number of rows matched.
        self.rowcount = len(rows)

    def all(self) -> list[Any]:
        return list(self._rows)

    def scalars(self) -> _Result:
        return self

    def first(self) -> Any:
        return self._rows[0] if self._rows else None

    def scalar_one(self) -> Any:
        if len(self._rows) != 1:
            raise AssertionError(f"expected one row, got {len(self._rows)}")
        return self._rows[0]

    async def __aiter__(self):
        for row in self._rows:
            yield row

    async def partitions(self, size):
        for i in range(0, len(self._rows), size):
            yield self._rows[i:i + size]

    async def close(self):
        pass

    def __iter__(self):
        return iter(self._rows)


class MemoryDB:
    def __init__(self, *rows: Base) -> None:
        self.tables: dict[Table, list[Any]] = {}
        self.added: list[Any] = []
        self.commits = 0
        self.flushes = 0
        self.executed: list[Any] = []
        for row in rows:
            self._store(row)

    # ------------------------------------------------------------------ data
    def _store(self, obj: Any) -> None:
        table = getattr(type(obj), "__table__", None)
        if table is None:
            return
        if getattr(obj, "id", None) is None and "id" in table.c:
            obj.id = uuid.uuid4()
        bucket = self.tables.setdefault(table, [])
        if not any(existing is obj for existing in bucket):
            bucket.append(obj)

    def rows(self, model: type[Base]) -> list[Any]:
        return list(self.tables.get(model.__table__, []))  # type: ignore[attr-defined]

    def added_of(self, model: type[Base]) -> list[Any]:
        return [o for o in self.added if isinstance(o, model)]

    # ---------------------------------------------------------- query engine
    def _select(self, stmt: Select) -> list[Any]:
        froms = stmt.get_final_froms()
        if len(froms) != 1 or not isinstance(froms[0], Table):
            raise NotImplementedError(f"Only single-table selects: {stmt}")
        rows = [r for r in self.tables.get(froms[0], []) if _matches(r, stmt.whereclause)]
        for clause in reversed(stmt._order_by_clauses):
            descending = False
            col = clause
            if isinstance(clause, UnaryExpression):
                descending = clause.modifier is operators.desc_op
                col = clause.element
            if not isinstance(col, Column):
                raise NotImplementedError(f"Unsupported ORDER BY: {clause!r}")
            rows.sort(key=lambda r, k=col.key: getattr(r, k), reverse=descending)
        if stmt._offset_clause is not None:
            rows = rows[_literal(stmt._offset_clause) :]
        if stmt._limit_clause is not None:
            rows = rows[: _literal(stmt._limit_clause)]

        columns = list(stmt.selected_columns)
        if len(columns) == 1 and isinstance(columns[0], sql_count):
            return [len(rows)]
        if len(columns) == 1 and isinstance(columns[0], Column):
            return [getattr(r, columns[0].key) for r in rows]
        if len(columns) > 1 and all(isinstance(c, Column) for c in columns):
            first = stmt.column_descriptions[0]
            if first["expr"] is not first["entity"]:
                return [tuple(getattr(r, c.key) for c in columns) for r in rows]
        return rows

    async def scalar(self, stmt: Any) -> Any:
        if not isinstance(stmt, Select):
            raise NotImplementedError(f"scalar() on {type(stmt).__name__}")
        found = self._select(stmt)
        return found[0] if found else None

    async def scalars(self, stmt: Any) -> _Result:
        return _Result(self._select(stmt))

    async def stream_scalars(self, stmt: Select) -> _Result:
        from sqlalchemy.sql import visitors
        from sqlalchemy.sql.selectable import ScalarSelect

        def expand(expr):
            if isinstance(expr, BinaryExpression) and isinstance(expr.right, ScalarSelect):
                if expr.operator is operators.in_op:
                    return expr.left.in_(self._select(expr.right.element))
            return None

        return await self.scalars(visitors.replacement_traverse(stmt, {}, expand))

    async def execute(self, stmt: Any) -> _Result:
        self.executed.append(stmt)
        if isinstance(stmt, Update):
            hit = [r for r in self.tables.get(stmt.table, []) if _matches(r, stmt.whereclause)]
            for row in hit:
                for column, value in stmt._values.items():
                    setattr(row, column.key, _literal(value))
            if stmt._returning:
                [column] = stmt._returning
                return _Result([getattr(row, column.key) for row in hit])
            return _Result(hit)
        if isinstance(stmt, Select):
            if not stmt.get_final_froms() and "pg_advisory_xact_lock" in str(stmt):
                return _Result([])
            return _Result(self._select(stmt))
        raise NotImplementedError(f"execute() on {type(stmt).__name__}")

    async def stream(self, stmt):
        return await self.execute(stmt)

    # ----------------------------------------------------------- unit of work
    @asynccontextmanager
    async def begin_nested(self) -> AsyncIterator[None]:
        tables = {table: rows.copy() for table, rows in self.tables.items()}
        snapshots = [(row, vars(row).copy()) for rows in tables.values() for row in rows]
        added = len(self.added)
        try:
            yield
        except Exception:
            self.tables = tables
            del self.added[added:]
            for row, state in snapshots:
                vars(row).clear()
                vars(row).update(state)
            raise

    def add(self, obj: Any) -> None:
        self.added.append(obj)
        self._store(obj)

    def add_all(self, objs: Iterable[Any]) -> None:
        for obj in objs:
            self.add(obj)

    async def flush(self) -> None:
        self.flushes += 1

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        return None

    async def refresh(self, obj: Any) -> None:
        if getattr(obj, "id", None) is None:
            obj.id = uuid.uuid4()
        now = datetime.now(UTC)
        if getattr(obj, "created_at", None) is None:
            obj.created_at = now
        if hasattr(type(obj), "updated_at") and getattr(obj, "updated_at", None) is None:
            obj.updated_at = now
