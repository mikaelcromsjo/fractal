# main.py
"""
Application entrypoint. Includes routers and mounts.
"""

import asyncpg
from fastapi import FastAPI, Request, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse
from typing import Optional
import asyncio
import mimetypes

from routers import fractal_routers, meetings_router, meeting_pages, guidance_router, demo_router
from services import logredact
from services.httpguard import MeetingHeadersMiddleware
from config.settings import settings
from mako.lookup import TemplateLookup
from fastapi.staticfiles import StaticFiles
import os


from contextlib import asynccontextmanager
from telegram.bot import init_bot
from aiogram.types import BotCommand, MenuButtonCommands, BotCommandScopeAllPrivateChats

from services.fractal_service import poll_worker
from services import meeting_service
from infrastructure.db.session import AsyncSessionLocal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from infrastructure.db.session import Base  # adjust import to your Base


DATABASE_ADMIN_URL = "postgresql://fractal_user:fractal_pass@db:5432/postgres"
TEST_DB_NAME = "test_fractal_db"
DATABASE_URL = f"postgresql+asyncpg://fractal_user:fractal_pass@db:5432/{TEST_DB_NAME}"


async def recreate_test_db():
    conn = await asyncpg.connect(DATABASE_ADMIN_URL)
    # Terminate connections to the test DB
    await conn.execute(f"""
        SELECT pg_terminate_backend(pid)
        FROM pg_stat_activity
        WHERE datname = '{TEST_DB_NAME}' AND pid <> pg_backend_pid();
    """)
    # Drop and create DB
    await conn.execute(f"DROP DATABASE IF EXISTS {TEST_DB_NAME};")
    await conn.execute(f"CREATE DATABASE {TEST_DB_NAME};")
    await conn.close()
    print(f"Database '{TEST_DB_NAME}' recreated successfully.")


MIGRATIONS = [
    # 2026-12-11: proposal votes belong to the round they were cast in
    "ALTER TABLE proposal_votes ADD COLUMN IF NOT EXISTS round_id INTEGER REFERENCES rounds(id)",
    "CREATE INDEX IF NOT EXISTS ix_proposal_votes_round_id ON proposal_votes (round_id)",
    "ALTER TABLE proposal_votes DROP CONSTRAINT IF EXISTS uq_proposal_voter",
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_proposal_voter_round ON proposal_votes (proposal_id, voter_user_id, round_id)",

    # 2026-12-23: meetings (new tables contacts / notification_log / outbox come from create_all)
    "ALTER TABLE fractals ADD COLUMN IF NOT EXISTS slug VARCHAR(16)",
    "ALTER TABLE fractals ADD COLUMN IF NOT EXISTS host_user_id INTEGER REFERENCES users(id)",
    "CREATE UNIQUE INDEX IF NOT EXISTS ix_fractals_slug ON fractals (slug)",  # NULLs are allowed; backfill_slugs fills them
    "ALTER TABLE fractal_members ADD COLUMN IF NOT EXISTS confirmed_at TIMESTAMP WITH TIME ZONE",
    # 2026-12-23 (Phase 5): the contacts table is new in this release (create_all makes it); this line is for
    # databases that already got an earlier version of it (the dev database).
    "ALTER TABLE IF EXISTS contacts ADD COLUMN IF NOT EXISTS confirm_mail_at TIMESTAMP WITH TIME ZONE",
    # Existing members must keep taking part in running/planned fractals, so the column is
    # first added with default 'confirmed' (that fills the old rows), then the default
    # becomes 'signed_up' for new rows. Only runs when the column is not there yet.
    """DO $$ BEGIN
        IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                       WHERE table_name = 'fractal_members' AND column_name = 'status') THEN
            ALTER TABLE fractal_members ADD COLUMN status VARCHAR(20) NOT NULL DEFAULT 'confirmed';
            ALTER TABLE fractal_members ALTER COLUMN status SET DEFAULT 'signed_up';
            UPDATE fractal_members SET confirmed_at = joined_at WHERE confirmed_at IS NULL;
        END IF;
    END $$""",
]


async def run_migrations(conn):
    """Bring an existing database up to the models. No migration tool here:
    every statement is safe to run on each start."""
    for ddl in MIGRATIONS:
        await conn.execute(text(ddl))
    filled = await meeting_service.backfill_slugs(conn)
    if filled:
        print(f"Gave {filled} existing fractals a public slug.")


async def create_tables():
    engine = create_async_engine(DATABASE_URL, echo=True)
    async with engine.begin() as conn:
        print("Creating all tables...")
        await conn.run_sync(Base.metadata.create_all)
        await run_migrations(conn)
    await engine.dispose()
    print("Tables created successfully.")


@asynccontextmanager
async def lifespan(app: FastAPI):


#    await recreate_test_db()
    await create_tables()

    print("🚀 Starting")
    bot, _ = init_bot()


    # Telegram setup must not take the web app down with it (e.g. a revoked
    # BOT_TOKEN makes these calls raise Unauthorized).
    try:
        await bot.delete_webhook(drop_pending_updates=True)
        await bot.set_webhook(f"https://fractal.ia-ai.se/api/v1/fractals/webhook/{settings.bot_token}")

        # Private chat commands
        private_commands = [
            BotCommand(command="start", description="Show Menu"),
            BotCommand(command="help", description="Information"),
            BotCommand(command="dashboard", description="Fractal App"),
        ]

        # Set PRIVATE chat commands
        await bot.set_my_commands(
            private_commands,
            scope=BotCommandScopeAllPrivateChats()
        )
        print("✅ Bot menu commands set!")
    except Exception as e:
        print(f"❌ Telegram bot setup failed, continuing without it: {e}")

    poll_task = None
    if getattr(app.state, "poller_started", False):
        print("⚠️ Poller already running. Skipping duplicate start.")
    else:
        app.state.poller_started = True
        poll_task = asyncio.create_task(poll_worker(AsyncSessionLocal, poll_interval=60))
        print("🌀 Poll worker started in background.")
    try:
        yield
    finally:
        print("🛑 Shutting down bot...")
        if poll_task is not None:
            app.state.poller_started = False
            poll_task.cancel()
            try:
                await poll_task
            except asyncio.CancelledError:
                pass
        await bot.session.close()
        print("✅ Bot shutdown complete.")


# Apply lifespan to your app
app = FastAPI(lifespan=lifespan)

STATIC_DIR = "/app/static"  # inside your Docker container

# make sure the folder exists
os.makedirs(STATIC_DIR, exist_ok=True)

# The slim Docker image's type table does not know WebP (the demo puppet's pictures): without this they go out as
# application/octet-stream.
mimetypes.add_type("image/webp", ".webp")
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

# Security headers and a body-size limit for the meeting pages and API (see services/httpguard.py).
app.add_middleware(MeetingHeadersMiddleware)

# Basic CORS (adjust origins in production)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# include routers
app.include_router(fractal_routers.router, prefix="/api/v1/fractals", tags=["fractals"])
app.include_router(meetings_router.router, prefix="/api/v1/meetings", tags=["meetings"])
app.include_router(guidance_router.router, prefix="/api/v1/guidance", tags=["guidance"])
app.include_router(demo_router.api, prefix="/api/v1/demo", tags=["demo"])
# The human pages (/m/new, /m/<slug>, ...): no prefix, they are the links people share.
app.include_router(meeting_pages.router, include_in_schema=False)
app.include_router(demo_router.pages, include_in_schema=False)   # /demo

# Host/attendee/verify links carry a secret in the path: keep it out of the access log.
logredact.install()

@app.get("/health")
async def health():
    """Health / basic info endpoint."""
    return {"status": "ok", "service": "fractal-backend", "env": settings.ENV}


@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    """Marketing landing page — links into /app (the standalone web app)."""
    template = fractal_routers.templates.get_template("landing.html")
    return HTMLResponse(template.render(request=request))


@app.get("/app", response_class=HTMLResponse)
async def web_app_entry(
    request: Request,
    fractal_id: Optional[str] = Query(None, description="Fractal id or name to join/view"),
    demo: Optional[str] = Query(None, description="1 = the Circle page of a demo (adds the demo guide bar)"),
):
    """Standalone (non-Telegram) web app entry point — same dashboard.html,
    rendered in web_mode so it authenticates via a browser-generated guest id
    instead of Telegram init_data."""
    template = fractal_routers.templates.get_template("dashboard.html")
    html = template.render(
        request=request,
        fractal_id=fractal_id,
        default_name="Guest",
        settings=settings,
        web_mode=True,
        demo_mode=(demo == "1"),
    )
    return HTMLResponse(html)


