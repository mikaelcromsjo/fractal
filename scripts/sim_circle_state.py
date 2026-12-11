"""Read-only: print one round's Circles as JSON (members, proposals, comments).

Used by simulate_agents_demo.py for rounds after the first, where the app has
moved the winning proposals into new Circles. Run inside the container:

    docker exec fractal python scripts/sim_circle_state.py <round_id>
"""
import asyncio
import json
import sys

sys.path.insert(0, "/app")

from sqlalchemy import select  # noqa: E402

from infrastructure.db.session import AsyncSessionLocal  # noqa: E402
from infrastructure.models import Comment, Group, GroupMember, Proposal, User  # noqa: E402


async def main(round_id: int) -> None:
    async with AsyncSessionLocal() as db:
        groups = (await db.execute(
            select(Group).where(Group.round_id == round_id).order_by(Group.id)
        )).scalars().all()

        out = []
        for g in groups:
            members = (await db.execute(
                select(User.id, User.username)
                .join(GroupMember, GroupMember.user_id == User.id)
                .where(GroupMember.group_id == g.id)
            )).all()
            proposals = (await db.execute(
                select(Proposal).where(Proposal.group_id == g.id).order_by(Proposal.id)
            )).scalars().all()

            props_out = []
            for p in proposals:
                comments = (await db.execute(
                    select(Comment).where(Comment.proposal_id == p.id).order_by(Comment.id)
                )).scalars().all()
                props_out.append({
                    "id": p.id,
                    "title": p.title,
                    "body": p.body or "",
                    "creator_user_id": p.creator_user_id,
                    "comments": [
                        {"id": c.id, "user_id": c.user_id, "group_id": c.group_id, "text": c.text}
                        for c in comments
                    ],
                })

            out.append({
                "group_id": g.id,
                "members": [{"user_id": uid, "username": name} for uid, name in members],
                "proposals": props_out,
            })

    print("@@JSON@@" + json.dumps(out))


if __name__ == "__main__":
    asyncio.run(main(int(sys.argv[1])))
