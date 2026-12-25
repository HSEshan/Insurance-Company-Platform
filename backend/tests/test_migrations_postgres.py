"""Alembic migrations against a real Postgres server.

Skipped unless ``TEST_POSTGRES_URL`` points at a Postgres server the tests may
create databases on, e.g.::

    TEST_POSTGRES_URL=postgresql://user:password@localhost:5432/postgres

Each test creates its own scratch database (``migtest_<random>``) on that
server and drops it afterwards, so the database named in the URL is only used
to connect and is never migrated or modified. The role needs ``CREATEDB``.

Alembic runs in a subprocess with ``DATABASE_URL`` pointed at the scratch
database: ``alembic/env.py`` reads ``settings.DATABASE_URL`` and reconfigures
logging, neither of which should leak into the rest of the test session.

Covered: base -> head, ``alembic check`` (models == migrations), head -> base
leaves nothing behind, re-upgrade gives the same schema, a per-revision
up/down/up stairway, the "existing database" branches of the idempotent
revisions (head -> 0001 -> head), and ``0009_endorsement_number_width``
(width, data kept, downgrade refuses to truncate).
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import uuid
from collections.abc import Iterator
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy.engine import URL, make_url

asyncpg = pytest.importorskip("asyncpg")

ADMIN_URL_ENV = "TEST_POSTGRES_URL"
BACKEND_DIR = Path(__file__).resolve().parents[1]

pytestmark = pytest.mark.skipif(
    not os.environ.get(ADMIN_URL_ENV),
    reason=f"{ADMIN_URL_ENV} not set (Postgres migration tests)",
)


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


def _admin_url() -> URL:
    return make_url(os.environ[ADMIN_URL_ENV])


def _dsn(url: URL, database: str) -> str:
    """Plain ``postgresql://`` DSN for asyncpg."""
    return url.set(drivername="postgresql", database=database).render_as_string(
        hide_password=False
    )


def _sqlalchemy_url(url: URL, database: str) -> str:
    """Async SQLAlchemy URL, as ``settings.DATABASE_URL`` expects."""
    return url.set(drivername="postgresql+asyncpg", database=database).render_as_string(
        hide_password=False
    )


def _script() -> ScriptDirectory:
    cfg = Config(str(BACKEND_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
    return ScriptDirectory.from_config(cfg)


def _revisions_base_to_head() -> list[tuple[str, str]]:
    """``(revision, down_revision or "base")`` from the first revision to head."""
    revs = list(_script().walk_revisions("base", "heads"))
    revs.reverse()
    out = []
    for rev in revs:
        down = rev.down_revision
        assert down is None or isinstance(down, str), "merge revisions not expected"
        out.append((rev.revision, down or "base"))
    return out


HEAD = "0011_notification_outbox"
PRE_0009 = "0008_claim_indexes"


async def _fetch(dsn: str, sql: str, *args: Any) -> list[Any]:
    conn = await asyncpg.connect(dsn)
    try:
        return list(await conn.fetch(sql, *args))
    finally:
        await conn.close()


async def _execute(dsn: str, sql: str, *args: Any) -> None:
    conn = await asyncpg.connect(dsn)
    try:
        await conn.execute(sql, *args)
    finally:
        await conn.close()


class ScratchDB:
    def __init__(self, admin: URL, name: str) -> None:
        self.name = name
        self.dsn = _dsn(admin, name)
        self.sqlalchemy_url = _sqlalchemy_url(admin, name)

    def alembic(self, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        env = {**os.environ, "DATABASE_URL": self.sqlalchemy_url}
        proc = subprocess.run(
            [sys.executable, "-m", "alembic", "-c", "alembic.ini", *args],
            cwd=BACKEND_DIR,
            env=env,
            capture_output=True,
            text=True,
            timeout=300,
        )
        if check and proc.returncode != 0:
            pytest.fail(
                f"alembic {' '.join(args)} exited {proc.returncode}\n"
                f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
            )
        return proc

    def fetch(self, sql: str, *args: Any) -> list[Any]:
        return asyncio.run(_fetch(self.dsn, sql, *args))

    def execute(self, sql: str, *args: Any) -> None:
        asyncio.run(_execute(self.dsn, sql, *args))

    def current(self) -> str | None:
        """The revision stamped in ``alembic_version`` (None at base)."""
        exists = self.fetch("SELECT to_regclass('public.alembic_version') IS NOT NULL AS x")
        if not exists[0]["x"]:
            return None
        rows = self.fetch("SELECT version_num FROM alembic_version")
        assert len(rows) <= 1
        return rows[0]["version_num"] if rows else None

    def endorsement_number_width(self) -> int | None:
        rows = self.fetch(
            "SELECT character_maximum_length FROM information_schema.columns "
            "WHERE table_schema = 'public' AND table_name = 'endorsements' "
            "AND column_name = 'endorsement_number'"
        )
        return rows[0]["character_maximum_length"] if rows else None

    def snapshot(self) -> dict[str, Any]:
        """Order-independent description of everything in ``public``."""
        columns = {
            tuple(r)
            for r in self.fetch(
                "SELECT table_name, column_name, data_type, udt_name, "
                "character_maximum_length, numeric_precision, numeric_scale, "
                "is_nullable, column_default FROM information_schema.columns "
                "WHERE table_schema = 'public'"
            )
        }
        indexes = {
            tuple(r)
            for r in self.fetch(
                "SELECT tablename, indexname, indexdef FROM pg_indexes "
                "WHERE schemaname = 'public'"
            )
        }
        constraints = {
            tuple(r)
            for r in self.fetch(
                "SELECT c.conrelid::regclass::text, c.conname, c.contype, "
                "pg_get_constraintdef(c.oid) FROM pg_constraint c "
                "JOIN pg_namespace n ON n.oid = c.connamespace "
                "WHERE n.nspname = 'public'"
            )
        }
        # Labels as a set: label *order* legitimately differs. A fresh database
        # gets document_type in model order (claim_decision_letter second, from
        # create_all in 0001), while one that ran 0004 appends it last (ALTER TYPE
        # ... ADD VALUE). Nothing orders by document_type, and `alembic check`
        # does not compare enum order. See test_document_type_label_order below.
        enums = {
            r["typname"]: frozenset(r["labels"])
            for r in self.fetch(
                "SELECT t.typname, array_agg(e.enumlabel ORDER BY e.enumsortorder) AS labels "
                "FROM pg_type t JOIN pg_enum e ON e.enumtypid = t.oid "
                "JOIN pg_namespace n ON n.oid = t.typnamespace "
                "WHERE n.nspname = 'public' GROUP BY t.typname"
            )
        }
        sequences = {
            r["sequence_name"]
            for r in self.fetch(
                "SELECT sequence_name FROM information_schema.sequences "
                "WHERE sequence_schema = 'public'"
            )
        }
        return {
            "columns": columns,
            "indexes": indexes,
            "constraints": constraints,
            "enums": enums,
            "sequences": sequences,
        }

    def tables(self) -> set[str]:
        return {
            r["tablename"]
            for r in self.fetch("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
        }

    def insert_endorsement(self, number: str) -> uuid.UUID:
        """Insert user -> customer -> policy -> endorsement; return the endorsement id.

        Only columns that exist at every revision from ``0008`` on are used.
        """
        user_id, customer_id, policy_id, endorsement_id = (uuid.uuid4() for _ in range(4))
        suffix = endorsement_id.hex[:12]
        self.execute(
            "INSERT INTO users (id, email, hashed_password, first_name, last_name, role, "
            "is_active, must_reset_password) VALUES ($1, $2, 'x', 'Mig', 'Test', "
            "'customer', true, false)",
            user_id,
            f"mig-{suffix}@insureco.com",
        )
        self.execute(
            "INSERT INTO customers (id, user_id, date_of_birth, country) "
            "VALUES ($1, $2, $3, 'US')",
            customer_id,
            user_id,
            date(1990, 1, 1),
        )
        self.execute(
            "INSERT INTO policies (id, policy_number, customer_id, policy_type, status, "
            "effective_date, expiration_date, annual_premium, payment_frequency) "
            "VALUES ($1, $2, $3, 'auto', 'active', $4, $5, 1200, 'monthly')",
            policy_id,
            f"AUTO-MIG-{suffix}",
            customer_id,
            date(2026, 1, 1),
            date(2027, 1, 1),
        )
        self.execute(
            "INSERT INTO endorsements (id, policy_id, endorsement_number, type, "
            "effective_date, status) VALUES ($1, $2, $3, 'other', $4, 'pending')",
            endorsement_id,
            policy_id,
            number,
            date(2026, 6, 1),
        )
        return endorsement_id

    def endorsement_number(self, endorsement_id: uuid.UUID) -> str:
        rows = self.fetch(
            "SELECT endorsement_number FROM endorsements WHERE id = $1", endorsement_id
        )
        return rows[0]["endorsement_number"]


@pytest.fixture
def db() -> Iterator[ScratchDB]:
    admin = _admin_url()
    admin_db = admin.database or "postgres"
    name = f"migtest_{uuid.uuid4().hex[:12]}"
    asyncio.run(_execute(_dsn(admin, admin_db), f'CREATE DATABASE "{name}"'))
    try:
        yield ScratchDB(admin, name)
    finally:
        asyncio.run(
            _execute(_dsn(admin, admin_db), f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        )


# --------------------------------------------------------------------------- #
# Revision graph (no database needed beyond the skip gate)
# --------------------------------------------------------------------------- #


def test_single_linear_history_ending_at_0011() -> None:
    script = _script()
    assert script.get_heads() == [HEAD]
    revs = _revisions_base_to_head()
    assert revs[0] == ("0001_initial", "base")
    assert revs[-1] == (HEAD, "0010_idempotency_keys")
    # Linear: each revision's parent is the previous one.
    for (prev, _), (_, down) in zip(revs, revs[1:], strict=False):
        assert down == prev


# --------------------------------------------------------------------------- #
# Full upgrade / downgrade / re-upgrade
# --------------------------------------------------------------------------- #


def test_upgrade_to_head_matches_the_models(db: ScratchDB) -> None:
    db.alembic("upgrade", "head")
    assert db.current() == HEAD
    proc = db.alembic("check", check=False)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "No new upgrade operations detected" in proc.stdout + proc.stderr
    assert db.endorsement_number_width() == 40
    assert {
        "policy_number_auto",
        "policy_number_home",
        "policy_number_life",
        "claim_number_seq",
    } <= db.snapshot()["sequences"]
    assert "claim_decision_letter" in db.snapshot()["enums"]["document_type"]


def test_downgrade_to_base_removes_everything_and_reupgrade_is_identical(
    db: ScratchDB,
) -> None:
    db.alembic("upgrade", "head")
    fresh = db.snapshot()

    db.alembic("downgrade", "base")
    assert db.current() is None
    assert db.tables() == {"alembic_version"}
    after_down = db.snapshot()
    assert after_down["enums"] == {}
    assert after_down["sequences"] == set()
    assert {c[0] for c in after_down["columns"]} == {"alembic_version"}

    db.alembic("upgrade", "head")
    assert db.current() == HEAD
    assert db.snapshot() == fresh
    proc = db.alembic("check", check=False)
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_every_revision_downgrades_and_reupgrades(db: ScratchDB) -> None:
    """Stairway: for each revision, upgrade to it, step back down, step up again."""
    for rev, down in _revisions_base_to_head():
        db.alembic("upgrade", rev)
        assert db.current() == rev
        at_rev = db.snapshot()
        db.alembic("downgrade", down)
        assert db.current() == (None if down == "base" else down)
        db.alembic("upgrade", rev)
        assert db.current() == rev
        assert db.snapshot() == at_rev, f"{rev}: schema differs after down/up"
    proc = db.alembic("check", check=False)
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_existing_database_path_from_0001_reaches_the_model_schema(db: ScratchDB) -> None:
    """head -> 0001 strips what 0002-0009 add, so the re-upgrade runs their
    "column/table missing" branches, as on a database created before them."""
    db.alembic("upgrade", "head")
    fresh = db.snapshot()

    db.alembic("downgrade", "0001_initial")
    stripped = db.snapshot()
    stripped_cols = {(c[0], c[1]) for c in stripped["columns"]}
    assert "chat_sessions" not in db.tables()
    assert "chat_messages" not in db.tables()
    assert ("quotes", "rating_factors") not in stripped_cols
    assert ("users", "must_reset_password") not in stripped_cols
    assert ("users", "mfa_method") not in stripped_cols
    assert "mfa_method" not in stripped["enums"]
    assert "claim_decision_letter" not in stripped["enums"]["document_type"]
    assert not stripped["sequences"]
    assert "ix_claims_adjuster_id_policy_id" not in {i[1] for i in stripped["indexes"]}
    assert db.endorsement_number_width() == 20

    db.alembic("upgrade", "head")
    assert db.snapshot() == fresh
    proc = db.alembic("check", check=False)
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_document_type_label_order_depends_on_the_upgrade_path(db: ScratchDB) -> None:
    """Documents the one known difference between a fresh and an upgraded schema.

    Same labels either way; only the enum sort order differs (see snapshot()).
    """
    order = (
        "SELECT array_agg(e.enumlabel ORDER BY e.enumsortorder) AS labels FROM pg_enum e "
        "JOIN pg_type t ON t.oid = e.enumtypid WHERE t.typname = 'document_type'"
    )
    from app.models.enums import DocumentType

    db.alembic("upgrade", "head")
    fresh = list(db.fetch(order)[0]["labels"])
    assert fresh == [d.value for d in DocumentType]  # model order, via create_all

    db.alembic("downgrade", "0003_claim_seq")
    db.alembic("upgrade", "head")
    upgraded = list(db.fetch(order)[0]["labels"])
    assert upgraded[-1] == "claim_decision_letter"
    assert sorted(upgraded) == sorted(fresh)


# --------------------------------------------------------------------------- #
# 0009_endorsement_number_width
# --------------------------------------------------------------------------- #

REAL_NUMBER = "END-AUTO-2026-004201-001"  # 24 chars, the case from the incident
SHORT_NUMBER = "END-H-2026-000001-01"  # exactly 20 chars


def test_0009_widens_endorsement_number_and_keeps_existing_values(db: ScratchDB) -> None:
    assert len(SHORT_NUMBER) == 20
    db.alembic("upgrade", "head")
    db.alembic("downgrade", PRE_0009)
    assert db.endorsement_number_width() == 20
    short_id = db.insert_endorsement(SHORT_NUMBER)

    # Before 0009 a real-world number is rejected on INSERT.
    with pytest.raises(asyncpg.StringDataRightTruncationError):
        db.insert_endorsement(REAL_NUMBER)

    db.alembic("upgrade", HEAD)
    assert db.current() == HEAD
    assert db.endorsement_number_width() == 40
    assert db.endorsement_number(short_id) == SHORT_NUMBER

    real_id = db.insert_endorsement(REAL_NUMBER)
    assert db.endorsement_number(real_id) == REAL_NUMBER
    # Longest possible: END- + VARCHAR(30) policy number + -NNN = 38.
    longest = "END-" + "P" * 30 + "-001"
    assert len(longest) == 38
    db.insert_endorsement(longest)


def test_0009_downgrade_refuses_to_truncate_long_numbers(db: ScratchDB) -> None:
    db.alembic("upgrade", "head")
    real_id = db.insert_endorsement(REAL_NUMBER)

    proc = db.alembic("downgrade", PRE_0009, check=False)
    assert proc.returncode != 0
    assert "StringDataRightTruncation" in proc.stderr or "too long" in proc.stderr

    # The failed downgrade rolled back: still at head, still 40 wide, data intact.
    assert db.current() == HEAD
    assert db.endorsement_number_width() == 40
    assert db.endorsement_number(real_id) == REAL_NUMBER


def test_0009_downgrade_with_only_short_numbers_succeeds(db: ScratchDB) -> None:
    db.alembic("upgrade", "head")
    short_id = db.insert_endorsement(SHORT_NUMBER)

    db.alembic("downgrade", PRE_0009)
    assert db.current() == PRE_0009
    assert db.endorsement_number_width() == 20
    assert db.endorsement_number(short_id) == SHORT_NUMBER


def test_chat_refresh_after_commit(db: ScratchDB, monkeypatch: pytest.MonkeyPatch) -> None:
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

    from app.core.config import settings
    from app.services import chat_service

    db.alembic("upgrade", "head")
    monkeypatch.setattr(settings, "CHAT_WIDGET_ENABLED", True)

    async def exercise() -> None:
        engine = create_async_engine(db.sqlalchemy_url)
        try:
            async with AsyncSession(engine, expire_on_commit=False) as session:
                chat = await chat_service.start_session(session, context="landing", actor=None)
                updated, user, reply = await chat_service.send_message(
                    session, chat.id, "hello", None
                )
                assert updated.messages == [chat.messages[0], user, reply]
                human = await chat_service.escalate(session, chat.id, None)
                assert len(human.messages) == 5
                ai, user, reply = await chat_service.send_message(
                    session, chat.id, "return to assistant", None
                )
                assert len(ai.messages) == 8
                assert ai.messages[-3] is user and ai.messages[-1] is reply
                assert user.created_at < ai.messages[-2].created_at < reply.created_at
        finally:
            await engine.dispose()

    asyncio.run(exercise())


def test_0010_adds_keys_to_an_existing_database(db: ScratchDB) -> None:
    # Bypass 0001, which would already create the table from current metadata.
    db.execute("CREATE TABLE users (id uuid PRIMARY KEY)")
    user_id = uuid.uuid4()
    db.execute("INSERT INTO users (id) VALUES ($1)", user_id)
    db.alembic("stamp", "0009_endorsement_number_width")
    db.alembic("upgrade", "0010_idempotency_keys")
    assert db.fetch("SELECT id FROM users")[0]["id"] == user_id
    assert not db.fetch("SELECT * FROM idempotency_keys")
    assert db.fetch(
        "SELECT indexname FROM pg_indexes WHERE tablename = 'idempotency_keys' "
        "AND indexname = 'ix_idempotency_keys_created_at'"
    )


def test_0011_never_asks_for_email_on_existing_notices(db: ScratchDB) -> None:
    # Bypass 0001, which would already create the columns from current metadata.
    db.execute(
        "CREATE TABLE notifications (id uuid PRIMARY KEY, sent_via_email bool NOT NULL)"
    )
    db.execute("INSERT INTO notifications VALUES ($1, false)", uuid.uuid4())
    db.alembic("stamp", "0010_idempotency_keys")
    db.alembic("upgrade", "0011_notification_outbox")
    (row,) = db.fetch("SELECT * FROM notifications")
    assert row["email_requested_at"] is None and row["email_next_attempt_at"] is None
    assert row["email_attempts"] == 0
    # The previous version keeps running during a deploy and names neither column.
    db.execute(
        "INSERT INTO notifications (id, sent_via_email) VALUES ($1, false)", uuid.uuid4()
    )
