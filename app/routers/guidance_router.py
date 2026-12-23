# app/routers/guidance_router.py
"""The dashboard's guided banner (mounted at /api/v1/guidance, see main.py).

    GET  /api/v1/guidance?user_id=&fractal_id=   what this person should do next
         -> {ok, step, text, button, progress, round_ends_at, seconds_left, server_time, can_ask_help, video}
         (`video` is only true/false: whether this person's Circle has a call. Never a token or a link.)
    POST /api/v1/guidance/stuck  {user_id, fractal_id?}   "I'm stuck": tell the host

Trust level: the SAME as the dashboard's other calls (get_next_card, vote_proposal, ...): the
browser says which `user_id` it is and the server believes it. So anyone who guesses a number
can read that person's progress counts and the round end time, and press "I'm stuck" for them
(rate limited per person, 5 minutes, so it cannot be used to flood the host). Nothing secret is
returned: no names, no emails, no tokens, no personal links. Retrofitting real authentication on
the old endpoints is a separate task (todo.txt / Phase 5). The token-protected twin of "I'm stuck"
is POST /api/v1/meetings/{slug}/me/{token}/stuck.
"""
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from infrastructure.db.session import get_async_session as get_db
from infrastructure.models import Fractal, User
from routers import meetings_router
from routers.meetings_router import _http_error
from services import guidance, meeting_service as meetings

router = APIRouter()


class StuckBody(BaseModel):
    user_id: int
    fractal_id: Optional[int] = None


@router.get("")
@router.get("/", include_in_schema=False)
async def get_guidance(user_id: int = Query(...), fractal_id: Optional[int] = Query(None),
                       db: AsyncSession = Depends(get_db)):
    now = datetime.now(timezone.utc)
    state = await guidance.load_state(db, user_id, fractal_id)
    answer = guidance.guide(state, now)
    return {"ok": True, **answer, "server_time": now.isoformat()}


@router.post("/stuck")
async def post_stuck(body: StuckBody, request: Request, db: AsyncSession = Depends(get_db)):
    # The number in the request is not proof of who is asking, so one address may only ask so often (Phase 5).
    if not meetings_router.stuck_ip_limiter.allow(meetings_router.client_ip(request)):
        raise meetings_router._too_many()
    user = await db.get(User, body.user_id)
    fractal_id = body.fractal_id or (user.active_fractal_id if user else None)
    fractal = await db.get(Fractal, fractal_id) if fractal_id else None
    if user is None or fractal is None:
        raise HTTPException(404, {"code": "not_found", "message": "unknown person or meeting"})
    try:
        await meetings.report_stuck(db, fractal, user.id)
    except meetings.MeetingError as exc:
        raise _http_error(exc) from None
    return {"ok": True, "message": "We told the host. Someone will help you soon."}
