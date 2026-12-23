"""Small builders shared by the meeting tests."""
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from infrastructure.models import Contact, FractalMember, NotificationLog, Outbox, User
from services import meeting_service as meetings

START = datetime(2027, 3, 10, 18, 0, tzinfo=timezone.utc)   # the fake meeting start
MINUTE, HOUR, DAY = timedelta(minutes=1), timedelta(hours=1), timedelta(days=1)


async def make_meeting(db, start=START, now=None, **kw):
    """A meeting created at `now` (default: 20 days before start)."""
    now = now or start - 20 * DAY
    kw.setdefault("name", "Test meeting")
    return (await meetings.create_meeting(db, start_at=start, now=now, **kw)).fractal


async def sign_up(db, fractal, email, now, verify=True, name=None):
    """Email sign-up at fake time `now`; verifies the address like a click on the mail link."""
    result = await meetings.signup_email(db, fractal, email, name or email.split("@")[0], now=now)
    if verify:
        contact = (await db.execute(select(Contact).where(Contact.user_id == result.user.id))).scalars().first()
        contact.verified_at = now
        await db.commit()
    return result.member


async def sign_up_many(db, fractal, count, now, verify=True):
    return [await sign_up(db, fractal, f"p{i}@example.com", now, verify=verify, name=f"Person{i}") for i in range(count)]


async def sent_kinds(db, fractal, user_id=None):
    """notification_log kinds (sorted) for the meeting, optionally for one user."""
    query = select(NotificationLog.kind).where(NotificationLog.fractal_id == fractal.id)
    if user_id is not None:
        query = query.where(NotificationLog.user_id == user_id)
    return sorted((await db.execute(query)).scalars().all())


async def outbox(db):
    return list((await db.execute(select(Outbox).order_by(Outbox.id))).scalars().all())


async def statuses(db, fractal):
    members = (await db.execute(select(FractalMember).where(FractalMember.fractal_id == fractal.id)
                                .order_by(FractalMember.id))).scalars().all()
    return [m.status for m in members]
