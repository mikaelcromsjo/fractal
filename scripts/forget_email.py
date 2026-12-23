"""Forget a person who asked to be deleted (GDPR "right to erasure"), found by email address.

    docker compose exec app python scripts/forget_email.py someone@example.com          # dry run: shows the counts, changes nothing
    docker compose exec app python scripts/forget_email.py someone@example.com --yes    # does it

Removes their contacts (email and Telegram), every email stored for them in the outbox, their notification log and
"I'm stuck" rows; marks their memberships as left; and anonymises the user row (name "Deleted person", the
Telegram / web id replaced, preferences emptied). Proposals and comments they already wrote stay (Circles that
happened keep their shape) under the name "Deleted person". Safe to run twice (the second run finds nothing).
Prints counts only, never the address. Run it on the server, in the app container: it is not a web page on purpose.
"""
import argparse
import asyncio
import sys

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("email", help="the person's email address")
    parser.add_argument("--yes", action="store_true", help="really do it (without it nothing is changed)")
    return parser.parse_args(argv)


async def main(email: str, yes: bool) -> int:
    from config.settings import settings
    from services import meeting_service as meetings

    engine = create_async_engine(settings.DATABASE_URL, poolclass=NullPool)
    Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        async with Session() as db:
            try:
                counts = await meetings.forget_email(db, email, commit=yes)
            except meetings.Invalid as exc:
                print(f"not an email address: {exc}")
                return 2
            if not yes:
                await db.rollback()
    finally:
        await engine.dispose()
    print(("DONE " if yes else "DRY RUN (nothing changed) ") + ", ".join(f"{k}: {v}" for k, v in counts.items()))
    return 0


if __name__ == "__main__":
    opts = parse_args()
    sys.exit(asyncio.run(main(opts.email, opts.yes)))
