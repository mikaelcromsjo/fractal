"""MIGRATIONS on a database made by the old code: idempotent, existing members stay in."""
import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from conftest import _admin_kwargs, _run_in_thread
from config.settings import settings
from infrastructure.db.session import Base
from main import run_migrations
import asyncpg

pytestmark = pytest.mark.asyncio
MIG_DB = "fractal_pytest_mig"

OLD_SCHEMA_DROPS = [
    "DROP TABLE IF EXISTS contacts, notification_log, outbox CASCADE",
    "ALTER TABLE fractals DROP COLUMN slug, DROP COLUMN host_user_id",
    "ALTER TABLE fractal_members DROP COLUMN status, DROP COLUMN confirmed_at",
]


@pytest_asyncio.fixture
async def old_database():
    """A database shaped like the one production has today (before the meeting columns)."""
    async def reset():
        conn = await asyncpg.connect(**_admin_kwargs())
        await conn.execute(f"DROP DATABASE IF EXISTS {MIG_DB} WITH (FORCE)")
        await conn.execute(f"CREATE DATABASE {MIG_DB}")
        await conn.close()

    _run_in_thread(reset)
    url = make_url(settings.TEST_DATABASE_URL).set(database=MIG_DB).render_as_string(hide_password=False)
    engine = create_async_engine(url, poolclass=NullPool)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        for ddl in OLD_SCHEMA_DROPS:
            await conn.execute(text(ddl))
        await conn.execute(text("INSERT INTO users (id, username, telegram_id) VALUES (1,'a','100'),(2,'b','101')"))
        await conn.execute(text("INSERT INTO fractals (id, name, start_date, status) VALUES "
                                "(1,'old1', now(), 'open'), (2,'old2', now(), 'waiting')"))
        await conn.execute(text("INSERT INTO fractal_members (fractal_id, user_id, joined_at) VALUES "
                                "(1,1,now()),(1,2,now()),(2,1,now())"))
    yield engine
    await engine.dispose()

    async def drop():
        conn = await asyncpg.connect(**_admin_kwargs())
        await conn.execute(f"DROP DATABASE IF EXISTS {MIG_DB} WITH (FORCE)")
        await conn.close()

    _run_in_thread(drop)


async def test_migrations_upgrade_an_old_database_and_can_run_twice(old_database):
    engine = old_database
    async with engine.begin() as conn:
        await run_migrations(conn)
        await conn.run_sync(Base.metadata.create_all)           # what create_tables does first on a real start
        rows = (await conn.execute(text("SELECT status, confirmed_at IS NOT NULL FROM fractal_members ORDER BY id"))).all()
        assert [tuple(r) for r in rows] == [("confirmed", True)] * 3        # everybody already in stays in
        slugs = [r[0] for r in (await conn.execute(text("SELECT slug FROM fractals ORDER BY id"))).all()]
        assert all(s and len(s) == 8 for s in slugs) and len(set(slugs)) == 2

    # a person who joins after the migration is NOT auto-confirmed
    async with engine.begin() as conn:
        await conn.execute(text("INSERT INTO fractal_members (fractal_id, user_id) VALUES (2, 2)"))
    async with engine.begin() as conn:
        await run_migrations(conn)                                         # second run: nothing changes
        statuses = [r[0] for r in (await conn.execute(text("SELECT status FROM fractal_members ORDER BY id"))).all()]
        assert statuses == ["confirmed"] * 3 + ["signed_up"]
        assert [r[0] for r in (await conn.execute(text("SELECT slug FROM fractals ORDER BY id"))).all()] == slugs
        # slugs are unique now: a duplicate is refused
        with pytest.raises(Exception):
            async with conn.begin_nested():
                await conn.execute(text("UPDATE fractals SET slug = :s"), {"s": slugs[0]})


async def test_new_tables_and_constraints_exist(db_factory):
    async with db_factory() as db:
        for table in ("contacts", "notification_log", "outbox"):
            assert (await db.execute(text(f"SELECT to_regclass('{table}')"))).scalar() == table
        names = {r[0] for r in (await db.execute(text(
            "SELECT conname FROM pg_constraint WHERE conname IN ('uq_notification_once','uq_contact_user_kind_address')"))).all()}
        assert names == {"uq_notification_once", "uq_contact_user_kind_address"}
        assert (await db.execute(text("SELECT indexdef FROM pg_indexes WHERE indexname='ix_fractals_slug'"))).scalar().startswith("CREATE UNIQUE")
