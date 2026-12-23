"""Fixtures for the meeting tests (tests/test_meetings_*.py).

They run against their own throw-away database (`fractal_pytest`, created on the same
Postgres server as TEST_DATABASE_URL and dropped at the end), never the dev app's data.
Outgoing messages are captured: emails go to the `outbox` table (SMTP_HOST is empty),
Telegram/web adapters are replaced by recorders.
"""
import asyncio
import threading

import asyncpg
import pytest
import pytest_asyncio
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from config.settings import settings
from infrastructure.db.session import Base
import infrastructure.models  # noqa: F401  (registers every table on Base)

TEST_DB_NAME = "fractal_pytest"


def _run_in_thread(coro_factory):
    """Run a coroutine on its own loop in another thread (keeps pytest-asyncio's loop alone)."""
    box = {}

    def target():
        try:
            box["value"] = asyncio.run(coro_factory())
        except BaseException as exc:  # noqa: BLE001
            box["error"] = exc

    thread = threading.Thread(target=target)
    thread.start()
    thread.join()
    if "error" in box:
        raise box["error"]
    return box.get("value")


def _admin_kwargs():
    url = make_url(settings.TEST_DATABASE_URL)
    return dict(host=url.host, port=url.port or 5432, user=url.username, password=url.password, database="postgres")


@pytest.fixture(scope="session")
def test_db_url():
    async def create():
        conn = await asyncpg.connect(**_admin_kwargs())
        await conn.execute(f"DROP DATABASE IF EXISTS {TEST_DB_NAME} WITH (FORCE)")
        await conn.execute(f"CREATE DATABASE {TEST_DB_NAME}")
        await conn.close()

    async def drop():
        conn = await asyncpg.connect(**_admin_kwargs())
        await conn.execute(f"DROP DATABASE IF EXISTS {TEST_DB_NAME} WITH (FORCE)")
        await conn.close()

    _run_in_thread(create)
    url = make_url(settings.TEST_DATABASE_URL).set(database=TEST_DB_NAME)
    full = url.render_as_string(hide_password=False)

    async def make_tables():
        engine = create_async_engine(full, poolclass=NullPool)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        await engine.dispose()

    _run_in_thread(make_tables)
    yield full
    _run_in_thread(drop)


@pytest.fixture(autouse=True)
def meeting_settings(monkeypatch, tmp_path):
    """Fixed secret, no SMTP, no Jitsi: the same on every machine. The wake file goes to a temp dir."""
    monkeypatch.setattr(settings, "APP_SECRET", "test-secret-for-pytest")
    monkeypatch.setattr(settings, "SMTP_HOST", "")
    monkeypatch.setattr(settings, "public_base_url", "https://fractal.example")
    for name in ("JITSI_DOMAIN", "JITSI_APP_ID", "JITSI_JWT_SECRET"):
        monkeypatch.setattr(settings, name, "")
    monkeypatch.setattr(settings, "JITSI_WAKE_FILE", str(tmp_path / "jitsi_wanted.json"))
    from services import video
    video.reset_ready_cache()


@pytest.fixture
def jitsi(monkeypatch):
    """Jitsi configured with dummy values (never the real secret). `jitsi.up` is what video.ready() answers."""
    from services import video

    class State:
        domain, app_id, secret, up = "meet.example.test", "fractal", "dummy-jitsi-secret-for-tests", True

    monkeypatch.setattr(settings, "JITSI_DOMAIN", State.domain)
    monkeypatch.setattr(settings, "JITSI_APP_ID", State.app_id)
    monkeypatch.setattr(settings, "JITSI_JWT_SECRET", State.secret)

    async def fake_ready(*args, **kwargs):
        return State.up

    monkeypatch.setattr(video, "ready", fake_ready)
    return State


@pytest_asyncio.fixture
async def db_factory(test_db_url):
    """A factory of sessions on an emptied test database (several = concurrent callers)."""
    engine = create_async_engine(test_db_url, poolclass=NullPool)
    async with engine.begin() as conn:
        names = ", ".join(t.name for t in Base.metadata.sorted_tables)
        await conn.exec_driver_sql(f"TRUNCATE {names} RESTART IDENTITY CASCADE")
    yield async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False, autoflush=False)
    await engine.dispose()


@pytest_asyncio.fixture
async def db(db_factory):
    async with db_factory() as session:
        yield session


class RecordingAdapter:
    """Stands in for the Telegram / web adapters: records instead of sending."""

    def __init__(self, channel="telegram", result=True, only_numeric=True):
        self.channel = channel
        self.result = result
        self.sent = []

    def address(self, recipient, spec):
        chat = recipient.telegram_chat_id()
        return str(chat) if chat is not None else None

    async def send(self, recipient, message, *, db):
        if isinstance(self.result, Exception):
            raise self.result
        if self.result:
            self.sent.append((recipient.user_id, message.event))
        return self.result


@pytest.fixture
def telegram():
    """Replace the real Telegram/web adapters; email stays real (-> outbox table)."""
    from services import notify as notify_module
    recorder = RecordingAdapter("telegram")
    original = list(notify_module.ADAPTERS)
    notify_module.ADAPTERS[:] = [recorder, notify_module.EmailAdapter()]
    yield recorder
    notify_module.ADAPTERS[:] = original


@pytest_asyncio.fixture
async def client(db_factory, telegram):
    import httpx
    from infrastructure.db.session import get_async_session
    from main import app
    from routers import meetings_router

    async def override():
        async with db_factory() as session:
            yield session

    app.dependency_overrides[get_async_session] = override
    for limiter in (meetings_router.signup_limiter, meetings_router.create_limiter, meetings_router.message_limiter,
                    meetings_router.video_limiter, meetings_router.video_ip_limiter, meetings_router.stuck_ip_limiter,
                    meetings_router.bad_link_limiter):
        limiter.reset()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c
    app.dependency_overrides.clear()
