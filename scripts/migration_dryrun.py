"""Migration dry run: the new code against a scratch copy of the LIVE database.

    docker compose -f docker-compose.dev.yml -p fractal-dev exec -T app python scripts/migration_dryrun.py [--db fractal_live_copy]

The copy (restored from a `box snap` dump of the live database, old schema) lives in the dev db container.
Everything this script does happens inside ONE database transaction that is ROLLED BACK at the end (Postgres DDL is
transactional), so the copy stays exactly as it was, nothing is created or dropped in it, and the script can be run
again and again. Nothing is committed, nothing is copied anywhere.

What it checks, and prints (counts only, never rows: the copy holds real names and Telegram ids):

  1. create_all + run_migrations run TWICE: no errors, how long each takes;
  2. every old table keeps its row count; every member is `confirmed`; every fractal has a unique slug;
     no old fractal looks like a new-flow meeting (`meta.meeting`); the new tables exist and are empty;
  3. the poller (`check_fractals`, real "now") run twice with EVERY outgoing channel replaced by a recorder
     (Telegram, websocket, email, the Telegram bot object itself, SMTP): what it WOULD do in the first minute after
     the deploy (start fractals, close rounds, flip rounds to "vote", messages), and that a second tick does nothing.

Exit code 1 when a check fails. Refuses to run on a database whose name does not contain "copy".
"""
import argparse
import asyncio
import contextlib
import io
import os
import re
import smtplib
import sys
import tempfile
import time
from collections import Counter
from datetime import datetime, timezone

from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

FAILED = []


def check(condition, text_):
    print(("  ok    " if condition else "  FAIL  ") + text_)
    if not condition:
        FAILED.append(text_)


def note(text_):
    print("        " + text_)


async def scalar(conn, sql, **params):
    return (await conn.execute(text(sql), params)).scalar_one()


async def table_counts(conn) -> dict:
    names = [r[0] for r in (await conn.execute(text(
        "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public' AND table_type = 'BASE TABLE' "
        "ORDER BY table_name"))).all()]
    counts = {}
    for name in names:
        assert re.fullmatch(r"[a-z0-9_]+", name), name
        counts[name] = await scalar(conn, f'SELECT count(*) FROM "{name}"')
    return counts


async def aggregates(conn) -> dict:
    """Counts only: how the fractals and rounds are spread over statuses, and how much content there is."""
    out = {}
    out["fractals"] = Counter(dict((await conn.execute(text("SELECT status, count(*) FROM fractals GROUP BY status"))).all()))
    out["rounds"] = Counter(dict((await conn.execute(text("SELECT status, count(*) FROM rounds GROUP BY status"))).all()))
    for table in ("groups", "group_members", "proposals", "comments", "proposal_votes", "fractal_members"):
        out[table] = await scalar(conn, f"SELECT count(*) FROM {table}")
    return out


def diff(before: dict, after: dict) -> list:
    lines = []
    for key in before:
        if before[key] != after[key]:
            if isinstance(before[key], Counter):
                lines.append(f"{key}: " + ", ".join(
                    f"{s} {before[key].get(s, 0)} -> {after[key].get(s, 0)}"
                    for s in sorted(set(before[key]) | set(after[key])) if before[key].get(s, 0) != after[key].get(s, 0)))
            else:
                lines.append(f"{key}: {before[key]} -> {after[key]}")
    return lines


async def what_is_due(conn, now) -> dict:
    """What the poller's rules say is due at `now`, from the data alone (a cross-check of what it then really does)."""
    waiting = await scalar(conn, "SELECT count(*) FROM fractals WHERE status = 'waiting' AND start_date <= :now", now=now)
    rounds = (await conn.execute(text(
        "SELECT r.status, count(*) FROM rounds r JOIN fractals f ON f.id = r.fractal_id "
        "WHERE r.status IN ('open', 'vote') AND (f.meta->>'round_time') IS NOT NULL "
        "AND r.started_at + ((f.meta->>'round_time')::int * interval '1 minute') <= :now GROUP BY r.status"), {"now": now})).all()
    half = await scalar(conn, (
        "SELECT count(*) FROM rounds r JOIN fractals f ON f.id = r.fractal_id "
        "WHERE r.status = 'open' AND (f.meta->>'round_time') IS NOT NULL "
        "AND r.started_at + ((f.meta->>'round_time')::int * interval '30 seconds') <= :now "
        "AND r.started_at + ((f.meta->>'round_time')::int * interval '1 minute') > :now"), now=now)
    return {"waiting_start_due": waiting, "rounds_past_end": dict(rounds), "open_rounds_past_half": half}


class Recorder:
    """Stands in for every way a message could leave the machine."""

    def __init__(self):
        self.sent = Counter()

    def __call__(self, name):
        async def record(*args, **kwargs):
            ids = args[0] if args and isinstance(args[0], (list, tuple, set)) else [None]
            self.sent[name] += max(1, len(ids))
        return record


def install_recorders(rec: Recorder):
    from services import fractal_service, notify as notify_module
    import telegram.service as tg

    for module in (fractal_service, tg):
        for name in ("send_message_to_telegram_users", "send_button_to_telegram_users"):
            if hasattr(module, name):
                setattr(module, name, rec("telegram:" + name))
    fractal_service.send_message_to_web_app_users = rec("web_app_push")

    class FakeBot:
        def __getattr__(self, name):
            return rec("bot." + name)

    tg.bot = FakeBot()

    def recording(adapter_cls):
        class Wrapped(adapter_cls):
            async def send(self, recipient, message, *, db):
                rec.sent[f"notify:{self.channel}:{message.event}"] += 1
                return True
        return Wrapped()

    notify_module.ADAPTERS[:] = [recording(notify_module.TelegramAdapter), recording(notify_module.EmailAdapter),
                                 recording(notify_module.WebAdapter)]

    def no_smtp(*args, **kwargs):
        raise RuntimeError("SMTP is switched off in the dry run")
    smtplib.SMTP = smtplib.SMTP_SSL = no_smtp


async def main(args):
    from config.settings import settings
    url = make_url(settings.TEST_DATABASE_URL).set(database=args.db)
    if "copy" not in args.db or url.host in ("fractal_db",):
        raise SystemExit(f"refusing to run on database {args.db!r} at {url.host}: it must be a scratch copy (name contains 'copy')")
    settings.SMTP_HOST = ""
    settings.JITSI_WAKE_FILE = os.path.join(tempfile.mkdtemp(prefix="dryrun-"), "wake.json")

    from infrastructure.db.session import Base
    import infrastructure.models  # noqa: F401
    import main as app_main

    engine = create_async_engine(url.render_as_string(hide_password=False), poolclass=NullPool)
    async with engine.connect() as conn:
        trans = await conn.begin()
        try:
            await run(conn, args, Base, app_main)
        finally:
            await trans.rollback()
            print("\nEverything above was rolled back: the copy is unchanged.")
    await engine.dispose()


async def run(conn, args, Base, app_main):
    print(f"\n1. the copy before the migration ({args.db})")
    before = await table_counts(conn)
    old_tables = sorted(before)
    note(f"{len(old_tables)} tables, {sum(before.values())} rows in all")
    members_before = before.get("fractal_members", 0)
    fractals_before = before.get("fractals", 0)
    note(f"fractals {fractals_before}, fractal_members {members_before}, users {before.get('users')}")
    check(members_before == args.expect_members, f"the copy has the expected {args.expect_members} members (it has {members_before})")
    check("contacts" not in before and "notification_log" not in before, "it is the OLD schema (no contacts / notification_log tables yet)")

    print("\n2. create_all + run_migrations, twice")
    timings, slug_fingerprint = [], None
    for n in (1, 2):
        started = time.perf_counter()
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf):
                await conn.run_sync(Base.metadata.create_all)
                await app_main.run_migrations(conn)
        except Exception as exc:  # noqa: BLE001
            check(False, f"run {n} raised {type(exc).__name__}: {str(exc)[:200]}")
            return
        elapsed = time.perf_counter() - started
        timings.append(elapsed)
        check(True, f"run {n}: no errors, {elapsed * 1000:.0f} ms" + (f" ({buf.getvalue().strip()})" if buf.getvalue().strip() else ""))
        fingerprint = await scalar(conn, "SELECT md5(string_agg(id::text || ':' || slug, ',' ORDER BY id)) FROM fractals")
        if n == 1:
            slug_fingerprint = fingerprint
        else:
            check(fingerprint == slug_fingerprint, "the second run changed no slug")

    print("\n3. what the migration did to the data")
    after = await table_counts(conn)
    changed = [t for t in old_tables if after[t] != before[t]]
    check(not changed, f"every old table has the same row count ({len(old_tables)} tables)" + (f"; changed: {changed}" if changed else ""))
    new_tables = sorted(set(after) - set(old_tables))
    note("new tables: " + ", ".join(f"{t} ({after[t]} rows)" for t in new_tables))
    check(all(after[t] == 0 for t in new_tables), "the new tables are empty")
    check({"contacts", "notification_log", "outbox", "help_requests"} <= set(new_tables), "contacts, notification_log, outbox, help_requests exist")
    statuses = dict((await conn.execute(text("SELECT status, count(*) FROM fractal_members GROUP BY status"))).all())
    check(statuses == {"confirmed": members_before}, f"all {members_before} members are 'confirmed' (found {statuses})")
    unconfirmed_date = await scalar(conn, "SELECT count(*) FROM fractal_members WHERE confirmed_at IS NULL")
    check(unconfirmed_date == 0, "every member has a confirmed_at")
    no_slug = await scalar(conn, "SELECT count(*) FROM fractals WHERE slug IS NULL OR slug = ''")
    distinct = await scalar(conn, "SELECT count(DISTINCT slug) FROM fractals")
    check(no_slug == 0 and distinct == fractals_before, f"all {fractals_before} fractals have a slug and the slugs are unique ({distinct} distinct)")
    bad_shape = await scalar(conn, r"SELECT count(*) FROM fractals WHERE slug !~ '^[abcdefghjkmnpqrstuvwxyz23456789]{8}$'")
    check(bad_shape == 0, "every slug has the public shape (8 characters, no look-alikes)")
    meeting = await scalar(conn, "SELECT count(*) FROM fractals WHERE jsonb_exists(meta::jsonb, 'meeting')")
    check(meeting == 0, "no old fractal has meta.meeting (so none is treated as a new-flow meeting)")
    check(await scalar(conn, "SELECT count(*) FROM information_schema.columns WHERE table_name = 'contacts' AND column_name = 'confirm_mail_at'") == 1,
          "contacts.confirm_mail_at exists")
    default = await scalar(conn, "SELECT column_default FROM information_schema.columns WHERE table_name = 'fractal_members' AND column_name = 'status'")
    check("signed_up" in (default or ""), f"new members default to 'signed_up' afterwards (column default {default})")
    note(f"migration time: first run {timings[0] * 1000:.0f} ms, second run {timings[1] * 1000:.0f} ms")

    print("\n4. the poller on the copy, real clock, every channel replaced by a recorder")
    from services import fractal_service
    rec = Recorder()
    install_recorders(rec)
    now = datetime.now(timezone.utc)
    note(f"clock: {now:%Y-%m-%d %H:%M} UTC")
    note("due by the data alone: " + str(await what_is_due(conn, now)))
    state0 = await aggregates(conn)
    note("the copy holds: fractals by status " + str(dict(state0["fractals"])) + ", rounds by status " + str(dict(state0["rounds"])))
    ticks = []
    for tick in (1, 2):
        db = AsyncSession(bind=conn, join_transaction_mode="create_savepoint", expire_on_commit=False)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            await fractal_service.check_fractals(db, now)
        await db.close()
        log = out.getvalue()
        ticks.append({
            "closed": log.count("CLOSING"), "halfway": log.count("HALFWAY"),
            "errors": log.count("💥") + log.count("❌"), "rounds_seen": log.count("Processing round"),
            "sent": Counter(rec.sent),
        })
        rec.sent.clear()
        if tick == 1:
            state1 = await aggregates(conn)
    state2 = await aggregates(conn)

    first = ticks[0]
    first["started"] = max(0, state0["fractals"].get("waiting", 0) - state1["fractals"].get("waiting", 0))
    ticks[1]["started"] = max(0, state1["fractals"].get("waiting", 0) - state2["fractals"].get("waiting", 0))
    print("   first tick, what it would do:")
    note(f"start waiting fractals: {first['started']}   close rounds: {first['closed']}   flip rounds to 'vote' (half-way): {first['halfway']}"
         f"   open/vote rounds looked at: {first['rounds_seen']}   errors: {first['errors']}")
    for line in diff(state0, state1) or ["no change in fractals / rounds / groups / content"]:
        note("data: " + line)
    note("messages that WOULD be sent: " + (", ".join(f"{k} x{v}" for k, v in sorted(first["sent"].items())) or "none"))
    check(first["errors"] == 0, "the poller logged no errors")
    check(not any(k.startswith("notify:") for k in first["sent"]), "no meeting message (email / reminder) is sent for old fractals")
    check(not os.path.exists(__import__("config.settings", fromlist=["settings"]).settings.JITSI_WAKE_FILE), "the video heartbeat file is not written (no new-flow meeting)")
    print("   second tick (a minute later in real life):")
    second = ticks[1]
    again = diff(state1, state2)
    note(f"start {second['started']}, close {second['closed']}, half-way {second['halfway']}, errors {second['errors']}; "
         f"messages {sum(second['sent'].values())}; data changes: {again or 'none'}")
    check(second["started"] == 0 and second["closed"] == 0 and second["halfway"] == 0 and not again,
          "a second tick changes nothing (idempotent)")

    print("\n5. positive control: is the harness able to see a send? (a throw-away old-style fractal, rolled back with everything else)")
    from datetime import timedelta
    from repositories.fractal_repos import create_fractal_repo
    from services import meeting_service
    db = AsyncSession(bind=conn, join_transaction_mode="create_savepoint", expire_on_commit=False)
    from infrastructure.models import FractalMember, User
    fractal = await create_fractal_repo(db, "dry-run control", "", now - timedelta(minutes=5), "waiting", None)
    for n in range(3):
        user = User(username=f"control{n}", telegram_id=str(990001 + n))
        db.add(user)
        await db.flush()
        db.add(FractalMember(fractal_id=fractal.id, user_id=user.id, status="confirmed"))
    await db.commit()
    rec.sent.clear()
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        await fractal_service.check_fractals(db, now)
    await db.refresh(fractal)
    note(f"control fractal after one tick: status '{fractal.status}', messages recorded: {dict(rec.sent)}")
    check(fractal.status == "open", "the poller starts an old-style fractal whose time has come (same as before the change)")
    check(sum(rec.sent.values()) > 0, "and the recorders did see its start messages (so 'none' above really means none)")
    await db.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--db", default="fractal_live_copy", help="name of the scratch copy (must contain 'copy')")
    parser.add_argument("--expect-members", type=int, default=491)
    opts = parser.parse_args()
    asyncio.run(main(opts))
    print("\nFAILED: " + "; ".join(FAILED) if FAILED else "\nAll checks passed.")
    sys.exit(1 if FAILED else 0)
