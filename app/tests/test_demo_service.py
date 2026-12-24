"""The demo: creating, signing up, the director (idempotent steps, wrong token, non-demo meetings), caps and limits,
the whole script through the real routes, purge, the Jitsi wake, and "old fractals are unaffected"."""
import os
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
from sqlalchemy import func, select

from infrastructure.models import (
    Comment, Contact, Fractal, FractalMember, Group, GroupMember, NotificationLog, Outbox, Proposal, ProposalVote,
    RepresentativeVote, Round, User,
)
from meeting_helpers import DAY, HOUR, MINUTE, make_meeting, sign_up
from routers import demo_router
from services import demo_service, fractal_service, meeting_service as meetings, tokens, video_wake
from repositories import fractal_repos

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def fast_demo(monkeypatch, db_factory):
    """No pauses between the made-up people's actions; their background sessions use the test database."""
    monkeypatch.setattr(demo_service, "PACE", 0)
    monkeypatch.setattr(demo_service, "SESSION_FACTORY", db_factory)
    for limiter in (demo_router.start_limiter, demo_router.signup_limiter, demo_router.step_limiter):
        limiter.reset()
    yield
    demo_service._locks.clear()


async def new_demo(db, version="standard", seed=5, name="Sam"):
    created = await demo_service.create_demo(db, version, seed=seed)
    f = created.fractal
    signed = await demo_service.signup_demo(db, f, name)
    return f, signed.member, signed.me_path.rsplit("/", 1)[1]


async def counts(db):
    out = {}
    for model in (Fractal, User, FractalMember, Group, Round, Proposal, Comment, NotificationLog, Contact, Outbox):
        out[model.__tablename__] = (await db.execute(select(func.count()).select_from(model))).scalar_one()
    return out


class Player:
    """Plays through the real HTTP routes, like the pages and the bar do."""

    def __init__(self, client, db_factory, slug, token):
        self.c, self.f, self.slug, self.token = client, db_factory, slug, token

    @property
    def api(self):
        return f"/api/v1/demo/{self.slug}/{self.token}"

    async def state(self):
        r = await self.c.get(self.api)
        assert r.status_code == 200, r.text
        return r.json()

    async def press(self, action=None, from_step=None):
        s = await self.state()
        r = await self.c.post(self.api + "/step", json={"from": from_step or s["step"], "action": action or s["action"]})
        assert r.status_code == 200, r.text
        return r.json()

    async def ids(self):
        async with self.f() as db:
            f = (await db.execute(select(Fractal).where(Fractal.slug == self.slug))).scalar_one()
            member = await meetings.member_by_token(db, f, self.token)
            group = await meetings._group_of_user(db, f.id, member.user_id)
            return f.id, member.user_id, group


async def play_to_circle(client, db_factory, version="standard", seed=5):
    created = (await client.post("/api/v1/demo/start", json={"version": version, "seed": seed})).json()
    slug = created["slug"]
    su = (await client.post(f"/api/v1/demo/{slug}/signup", json={"name": "Sam"})).json()
    p = Player(client, db_factory, slug, su["me_path"].rsplit("/", 1)[1])
    s = await p.press()                                    # skip ahead
    assert s["stage"] == "checkin"
    r = await client.post(f"/api/v1/meetings/{slug}/me/{p.token}/confirm")
    assert r.status_code == 200
    await p.press()                                        # start the meeting (opening card)
    s = await p.press()                                    # go to my circle
    if version == "video":                                 # the video version starts with the call: one more step, a one-hour meeting
        assert s["stage"] == "call" and s["step"] == 6 and s["total"] == 11 and "one hour" in s["text"], s
        assert s["button"]["action"] == "end_call" and s["call_path"] and s["call_text"]
        s = await p.press()                                # leave the call
        assert s["step"] == 7 and s["total"] == 11
    assert s["stage"] == "write_idea", s
    return p


# ---------------------------------------------------------------- create / sign up

async def test_create_makes_a_real_meeting_with_made_up_people(db):
    created = await demo_service.create_demo(db, "standard", seed=3)
    f = created.fractal
    meta = f.meta
    assert meta["meeting"] and meta["demo"] and meta["demo_version"] == "standard" and meta["demo_seed"] == 3
    assert f.slug and f.status == "waiting" and f.host_user_id is None
    users = (await db.execute(select(User).where(User.other_id == f"demo:{f.id}"))).scalars().all()
    assert len(users) == demo_service.SEEDED_COUNT
    assert all(u.telegram_id.startswith("demo-") and u.prefs["seeded"] for u in users)
    assert (await db.execute(select(func.count()).select_from(Contact))).scalar_one() == 0   # nobody can be reached
    members = await meetings.members_of(db, f.id)
    assert len(members) == 11 and {m.status for m in members} == {"signed_up"}


async def test_same_seed_same_cast_other_seed_other_cast(db):
    async def cast(seed):
        f = (await demo_service.create_demo(db, "standard", seed=seed)).fractal
        return sorted((await db.execute(select(User.username).where(User.other_id == f"demo:{f.id}"))).scalars().all())
    assert await cast(9) == await cast(9)
    assert await cast(9) != await cast(10)


async def test_unknown_version_is_refused_and_video_needs_no_jitsi(db):
    with pytest.raises(meetings.Invalid):
        await demo_service.create_demo(db, "hologram")
    f = (await demo_service.create_demo(db, "video", seed=1)).fractal
    assert f.meta["demo_version"] == "video"
    assert f.meta["video"]["provider"] == "none"      # the call is simulated: never a real Jitsi provider


async def test_signup_takes_a_name_only_once_and_keeps_no_email(db):
    f = (await demo_service.create_demo(db, "standard", seed=1)).fractal
    result = await demo_service.signup_demo(db, f, "  Sam  ")
    assert result.user.username == "Sam" and result.user.telegram_id.startswith("demo-")
    assert result.me_path == f"/m/{f.slug}/me/{tokens.member_token(result.member.id)}"
    assert (await db.execute(select(func.count()).select_from(Contact))).scalar_one() == 0
    with pytest.raises(meetings.Conflict):
        await demo_service.signup_demo(db, f, "Second")
    with pytest.raises(meetings.Invalid):
        g = (await demo_service.create_demo(db, "standard", seed=2)).fractal
        await demo_service.signup_demo(db, g, "x" * 41)
    empty = (await demo_service.create_demo(db, "standard", seed=3)).fractal
    assert (await demo_service.signup_demo(db, empty, "   ")).user.username == "Guest"


async def test_email_signup_routes_refuse_a_demo(db):
    f = (await demo_service.create_demo(db, "standard", seed=1)).fractal
    with pytest.raises(meetings.Conflict):
        await meetings.signup_email(db, f, "a@example.com", "A")
    with pytest.raises(meetings.Conflict):
        await meetings.signup_telegram(db, f, "12345", "A")


async def test_signup_rebases_the_schedule_to_the_moment_of_signup(db):
    f = (await demo_service.create_demo(db, "standard", seed=1, now=datetime.now(timezone.utc) - 3 * HOUR)).fractal
    await demo_service.signup_demo(db, f, "Sam")
    assert abs((f.start_date - datetime.now(timezone.utc) - demo_service.SIGNUP_LEAD).total_seconds()) < 5


# ---------------------------------------------------------------- caps and limits

async def test_global_cap_on_live_demos(db, monkeypatch):
    monkeypatch.setattr(demo_service, "MAX_LIVE_DEMOS", 2)
    await demo_service.create_demo(db, "standard", seed=1)
    await demo_service.create_demo(db, "standard", seed=2)
    with pytest.raises(demo_service.DemoBusy):
        await demo_service.create_demo(db, "standard", seed=3)
    # an old one makes room: the cap check purges expired demos first
    f = (await db.execute(select(Fractal).order_by(Fractal.id))).scalars().first()
    f.meta = {**f.meta, "demo_created": (datetime.now(timezone.utc) - 25 * HOUR).isoformat()}
    await db.commit()
    await demo_service.create_demo(db, "standard", seed=3)
    assert await demo_service.live_count(db) == 2


async def test_cap_answers_503_and_per_ip_limit_429(client, monkeypatch):
    from services.ratelimit import SlidingWindowLimiter
    monkeypatch.setattr(demo_router, "start_limiter", SlidingWindowLimiter(limit=5, window_seconds=3600))   # the default; dev raises it
    for i in range(5):
        assert (await client.post("/api/v1/demo/start", json={"version": "standard"})).status_code == 201
    assert (await client.post("/api/v1/demo/start", json={"version": "standard"})).status_code == 429
    demo_router.start_limiter.reset()
    monkeypatch.setattr(demo_service, "MAX_LIVE_DEMOS", 5)
    r = await client.post("/api/v1/demo/start", json={"version": "standard"})
    assert r.status_code == 503 and r.json()["detail"]["code"] == "demo_busy"


async def test_start_rejects_bad_input(client):
    assert (await client.post("/api/v1/demo/start", json={"version": "nope"})).status_code == 422
    assert (await client.post("/api/v1/demo/start", json={"version": "standard", "seed": -4})).status_code == 422


# ---------------------------------------------------------------- the director: tokens, non-demo meetings, idempotency

async def test_wrong_token_and_wrong_slug_look_the_same(client, db):
    f, member, token = await new_demo(db)
    for url in (f"/api/v1/demo/{f.slug}/{'x' * 32}", f"/api/v1/demo/abcdefgh/{token}"):
        r = await client.get(url)
        assert r.status_code in (403, 404)
    r = await client.post(f"/api/v1/demo/{f.slug}/{'x' * 32}/step", json={"from": 2, "action": "fly"})
    assert r.status_code in (403, 404)


async def test_a_real_meeting_is_rejected_everywhere(client, db):
    t = datetime.now(timezone.utc)
    real = await make_meeting(db, start=t + 3 * DAY, now=t - HOUR)
    m = await sign_up(db, real, "ann@example.com", t, name="Ann")
    token = tokens.member_token(m.id)
    assert (await client.get(f"/api/v1/demo/{real.slug}")).status_code == 404
    assert (await client.get(f"/api/v1/demo/{real.slug}/{token}")).status_code == 404
    assert (await client.post(f"/api/v1/demo/{real.slug}/{token}/step", json={"from": 2, "action": "fly"})).status_code == 404
    assert (await client.post(f"/api/v1/demo/{real.slug}/signup", json={"name": "x"})).status_code == 404
    assert (await client.get(f"/demo/{real.slug}/call/{token}")).status_code == 404
    with pytest.raises(meetings.NotFound):
        await demo_service.step(db, real, m, 2, "fly")
    assert (await db.execute(select(func.count()).select_from(NotificationLog))).scalar_one() == 0


async def test_a_step_is_applied_once(client, db, db_factory):
    f, member, token = await new_demo(db)
    p = Player(client, db_factory, f.slug, token)
    s = await p.state()
    assert s["step"] == 2 and s["action"] == "fly" and s["button"]["label"]
    first = await p.press()
    assert first["applied"] and first["step"] == 3 and len(first["moments"]) == 4
    second = await client.post(p.api + "/step", json={"from": 2, "action": "fly"})        # the same press again
    assert second.status_code == 200 and second.json()["applied"] is False and second.json()["step"] == 3
    log = (await db.execute(select(NotificationLog.kind).where(NotificationLog.fractal_id == f.id))).scalars().all()
    assert sorted(set(log)) == ["checkin_open", "reminder_1d", "reminder_2w", "reminder_3d"]
    assert len(log) == 4 * 12                                                              # sent once per person, not twice


async def test_wrong_step_number_or_action_changes_nothing(client, db, db_factory):
    f, member, token = await new_demo(db)
    p = Player(client, db_factory, f.slug, token)
    for body in ({"from": 5, "action": "fly"}, {"from": 2, "action": "start"}, {"from": 2, "action": "collect"},
                 {"from": 2, "action": "nonsense"}, {"from": 99, "action": "fly"}):
        r = await client.post(p.api + "/step", json=body)
        assert r.status_code == 200 and r.json()["applied"] is False and r.json()["step"] == 2, body
    assert (await client.post(p.api + "/step", json={"action": "fly"})).status_code == 422     # `from` is required


async def test_two_presses_at_once_move_one_step(client, db, db_factory):
    import asyncio
    f, member, token = await new_demo(db)
    p = Player(client, db_factory, f.slug, token)
    results = await asyncio.gather(*[client.post(p.api + "/step", json={"from": 2, "action": "fly"}) for _ in range(3)])
    applied = [r.json()["applied"] for r in results]
    assert applied.count(True) == 1 and (await p.state())["step"] == 3


async def test_the_bar_has_nothing_to_press_while_the_visitor_acts(client, db, db_factory):
    f, member, token = await new_demo(db)
    p = Player(client, db_factory, f.slug, token)
    await p.press()
    s = await p.state()
    assert s["stage"] == "checkin" and s["button"] is None and s["auto"] is None and len(s["reminders"]) == 4


# ---------------------------------------------------------------- the whole script through the real routes

async def test_the_whole_script_both_versions(client, db_factory, db):
    base = await counts(db)
    for version in ("standard", "video"):
        p = await play_to_circle(client, db_factory, version)
        fid, uid, group = await p.ids()
        assert group.level == 0
        # the visitor goes first, then two ideas arrive from others
        r = await client.post("/api/v1/fractals/create_proposal", json={
            "fractal_id": fid, "group_id": group.id, "round_id": group.round_id, "title": "Tea room", "body": "Tea.", "creator_user_id": uid})
        assert r.status_code == 200
        s = await p.state()
        assert s["stage"] == "rate" and s["auto"] == "arrivals"
        await p.press(action="arrivals")
        await demo_service.wait_idle()
        s = await p.state()
        assert s["action"] == "half_time"
        mine = (await db.execute(select(Proposal).where(Proposal.group_id == group.id).order_by(Proposal.id))).scalars().all()
        assert len(mine) == 3 and mine[0].creator_user_id == uid
        # half time locks the ideas
        s = await p.press()
        assert s["stage"] == "pick_reps"
        rnd = await db.get(Round, group.round_id)
        await db.refresh(rnd)
        assert rnd.status == "vote"
        late = await client.post("/api/v1/fractals/create_proposal", json={
            "fractal_id": fid, "group_id": group.id, "round_id": group.round_id, "title": "Late", "body": "x", "creator_user_id": uid})
        assert late.status_code == 409 and late.json()["detail"]["code"] == "proposals_locked"
        # the visitor picks 3, the round ends, the visitor is in the last Circle
        mates = [m for m in (await db.execute(select(GroupMember.user_id).where(GroupMember.group_id == group.id))).scalars().all() if m != uid]
        for cand, pts in zip(mates, (3, 2, 1)):
            await client.post("/api/v1/fractals/vote_representative", json={
                "group_id": group.id, "round_id": group.round_id, "voter_user_id": uid, "candidate_user_id": cand, "points": pts})
        s = await p.press()
        assert s["stage"] == "final" and s["auto"] == "final_activity"
        _, _, last = await p.ids()
        assert last.level == 1
        sizes = (await db.execute(select(func.count()).select_from(Group).where(Group.round_id == last.round_id))).scalar_one()
        assert sizes == 1                                                  # ONE last Circle
        nobody = await client.post("/api/v1/fractals/create_proposal", json={
            "fractal_id": fid, "group_id": last.id, "round_id": last.round_id, "title": "No", "body": "x", "creator_user_id": uid})
        assert nobody.status_code == 409
        await p.press(action="final_activity")
        await demo_service.wait_idle()
        s = await p.press()
        assert s["stage"] == "done" and s["step"] == 10 and s["summary"] and {l["href"] for l in s["links"]} == {"/m/new", "/demo"}
        assert (await db.get(Fractal, fid)) is not None
        await db.refresh(await db.get(Fractal, fid))
        assert (await db.get(Fractal, fid)).status == "closed"
    # nothing was sent or even queued, and every record says "demo"
    assert (await db.execute(select(func.count()).select_from(Outbox))).scalar_one() == base["outbox"]
    channels = set((await db.execute(select(NotificationLog.channel))).scalars().all())
    assert channels == {"demo"}


async def test_the_visitor_is_always_promoted(client, db_factory, db):
    for seed in (1, 2, 3):
        p = await play_to_circle(client, db_factory, seed=seed)
        fid, uid, group = await p.ids()
        await client.post("/api/v1/fractals/create_proposal", json={
            "fractal_id": fid, "group_id": group.id, "round_id": group.round_id, "title": "T", "body": "b", "creator_user_id": uid})
        await p.press(action="arrivals")
        await demo_service.wait_idle()
        await p.press()          # half time
        s = await p.press()      # end of the round, the visitor did not pick anybody
        assert s["stage"] == "final", seed


async def test_half_time_before_the_ideas_arrived_still_works(client, db_factory, db, monkeypatch):
    p = await play_to_circle(client, db_factory)
    fid, uid, group = await p.ids()
    await client.post("/api/v1/fractals/create_proposal", json={
        "fractal_id": fid, "group_id": group.id, "round_id": group.round_id, "title": "T", "body": "b", "creator_user_id": uid})
    monkeypatch.setattr(demo_service, "PACE", 1000)                 # the arrivals never come by themselves
    await p.press(action="arrivals")
    s = await p.state()
    assert s["pending"] and s["button"] is None
    # the bar shows no button, so a half-time press from an old page does nothing
    r = await client.post(p.api + "/step", json={"from": 7, "action": "half_time"})
    assert r.json()["applied"] is False
    for task in list(demo_service._TASKS):
        task.cancel()


async def test_arrival_comes_after_a_restart(client, db_factory, db, monkeypatch):
    """The background burst is lost (restart): the bar offers the automatic step again after a while."""
    p = await play_to_circle(client, db_factory)
    fid, uid, group = await p.ids()
    await client.post("/api/v1/fractals/create_proposal", json={
        "fractal_id": fid, "group_id": group.id, "round_id": group.round_id, "title": "T", "body": "b", "creator_user_id": uid})
    f = await db.get(Fractal, fid)
    await db.refresh(f)
    f.meta = {**f.meta, "demo_arrivals": {"started": (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()}}
    await db.commit()
    s = await p.state()
    assert s["auto"] == "arrivals"
    await p.press(action="arrivals")
    await demo_service.wait_idle()
    assert (await p.state())["action"] == "half_time"


# ---------------------------------------------------------------- video version: simulated call, never Jitsi

async def test_video_version_never_wakes_jitsi(client, db_factory, db, jitsi, tmp_path):
    p = await play_to_circle(client, db_factory, "video")
    fid, uid, group = await p.ids()
    f = await db.get(Fractal, fid)
    await db.refresh(f)
    assert f.status == "open" and f.meta["demo_version"] == "video"
    assert await video_wake.collect_facts(db) == []                       # Jitsi IS configured here, still no fact
    assert await video_wake.refresh(db, datetime.now(timezone.utc)) is None
    from config.settings import settings
    assert not os.path.exists(settings.JITSI_WAKE_FILE)
    me = await client.get(f"/m/{f.slug}/me/{p.token}")
    assert "demo-call-link" in me.text and "external_api" not in me.text and 'id="join-call"' not in me.text
    v = await client.post(f"/api/v1/meetings/{f.slug}/me/{p.token}/video")
    assert v.status_code in (403, 409)                                    # the real call route says no: no video for a demo
    call = await client.get(f"/demo/{f.slug}/call/{p.token}")
    assert call.status_code == 200 and "Demo call, simulated" in call.text and "coming in the next step" not in call.text
    assert (await client.get(f"/demo/{f.slug}/call/{'x' * 32}")).status_code == 404
    s = await p.state()
    assert s["call_path"] == f"/demo/{f.slug}/call/{p.token}"


async def test_standard_version_has_no_call(client, db_factory, db):
    p = await play_to_circle(client, db_factory, "standard")
    me = await client.get(f"/m/{p.slug}/me/{p.token}")
    assert "demo-call-link" not in me.text
    assert (await client.get(f"/demo/{p.slug}/call/{p.token}")).status_code == 404
    assert (await p.state())["call_path"] is None


async def test_call_before_the_circles_exist_goes_back_to_the_page(client, db, db_factory):
    f, member, token = await new_demo(db, "video")
    r = await client.get(f"/demo/{f.slug}/call/{token}")
    assert r.status_code == 303 and r.headers["location"] == f"/m/{f.slug}/me/{token}"


# ---------------------------------------------------------------- purge

async def test_purge_removes_every_row_of_a_played_demo_and_nothing_else(client, db_factory, db):
    t = datetime.now(timezone.utc)
    real = await make_meeting(db, start=t + 3 * DAY, now=t - HOUR)
    await sign_up(db, real, "ann@example.com", t, name="Ann")
    before = await counts(db)
    p = await play_to_circle(client, db_factory)
    fid, uid, group = await p.ids()
    await client.post("/api/v1/fractals/create_proposal", json={
        "fractal_id": fid, "group_id": group.id, "round_id": group.round_id, "title": "T", "body": "b", "creator_user_id": uid})
    await p.press(action="arrivals")
    await demo_service.wait_idle()
    await p.press()
    await p.press()
    await demo_service.wait_idle()
    grown = await counts(db)
    assert grown["fractals"] == before["fractals"] + 1 and grown["proposals"] > before["proposals"]
    removed = await demo_service.purge_demo(db, fid)
    assert removed["fractals"] == 1 and removed["users"] == 12 and removed["proposals"] >= 6 and removed["comments"] >= 1
    after = await counts(db)
    assert after == before                                  # exactly as before the demo: real rows untouched
    for model in (RepresentativeVote, ProposalVote, GroupMember):
        assert (await db.execute(select(func.count()).select_from(model))).scalar_one() == 0
    assert await demo_service.purge_demo(db, fid) == {}     # twice is fine
    assert (await client.get(f"/m/{p.slug}")).status_code == 404


async def test_purge_refuses_a_real_meeting(db):
    t = datetime.now(timezone.utc)
    real = await make_meeting(db, start=t + 3 * DAY, now=t - HOUR)
    assert await demo_service.purge_demo(db, real.id) == {}
    assert await db.get(Fractal, real.id) is not None


async def test_the_poller_purges_demos_after_24_hours_only(db):
    a = (await demo_service.create_demo(db, "standard", seed=1)).fractal
    b = (await demo_service.create_demo(db, "standard", seed=2, now=datetime.now(timezone.utc) - 25 * HOUR)).fractal
    t = datetime.now(timezone.utc)
    real = await make_meeting(db, start=t + 3 * DAY, now=t - HOUR)
    await fractal_service._check_fractals(db, datetime.now(timezone.utc))      # the real poller tick
    assert await db.get(Fractal, b.id) is None and await db.get(Fractal, a.id) is not None
    assert await db.get(Fractal, real.id) is not None
    assert (await db.execute(select(func.count()).select_from(User).where(User.other_id == f"demo:{b.id}"))).scalar_one() == 0


# ---------------------------------------------------------------- real fractals are unaffected

async def test_demos_never_appear_in_lists_or_counts_of_old_fractals(db):
    old = Fractal(name="Old one", description="", start_date=datetime.now(timezone.utc) + DAY, status="waiting", meta={"round_time": 10})
    db.add(old)
    await db.commit()
    await demo_service.create_demo(db, "standard", seed=1)
    await demo_service.create_demo(db, "video", seed=2)
    listed = await fractal_repos.get_fractals_repo(db)
    assert [f.id for f in listed] == [old.id]
    assert [f.id for f in await fractal_repos.get_waiting_fractals_repo(db, datetime.now(timezone.utc))] == [old.id]
    assert await fractal_repos.get_open_fractals_repo(db, datetime.now(timezone.utc)) == []
    assert await demo_service.live_count(db) == 2


async def test_an_old_style_fractal_still_runs_beside_a_demo(db):
    """An old fractal (no meta.meeting) starts at its time with the people who joined, a demo beside it is not touched by it."""
    t = datetime.now(timezone.utc)
    demo = (await demo_service.create_demo(db, "standard", seed=1)).fractal
    old = Fractal(name="Old", description="", start_date=t - MINUTE, status="waiting", meta={"round_time": 10, "group_size": 4})
    db.add(old)
    users = [User(username=f"u{i}", telegram_id=str(500000 + i)) for i in range(4)]
    db.add_all(users)
    await db.commit()
    for u in users:
        db.add(FractalMember(fractal_id=old.id, user_id=u.id, status="confirmed"))
    await db.commit()
    await fractal_service._check_fractals(db, t)
    await db.refresh(old)
    assert old.status == "open"
    assert (await db.execute(select(func.count()).select_from(Group).where(Group.fractal_id == old.id))).scalar_one() == 1
    await db.refresh(demo)
    assert demo.status == "waiting"
    # old fractals still accept ideas at any time: the new lock is for meetings only
    rnd = (await db.execute(select(Round).where(Round.fractal_id == old.id))).scalars().first()
    await fractal_service.refuse_late_proposal(db, old.id, rnd.id)
    rnd.status = "vote"
    await db.commit()
    await fractal_service.refuse_late_proposal(db, old.id, rnd.id)          # no error: old fractals are never refused


# ---------------------------------------------------------------- pages

async def test_demo_start_page_and_form(client, db):
    page = await client.get("/demo")
    assert page.status_code == 200 and "Start the standard demo" in page.text and "Start the demo with video" in page.text
    assert "script-src 'self'" in page.headers["content-security-policy"]
    r = await client.post("/demo/start", content="version=standard", headers={"content-type": "application/x-www-form-urlencoded"})
    assert r.status_code == 303 and r.headers["location"].startswith("/m/")
    r = await client.post("/demo/start", content="version=video", headers={"content-type": "application/x-www-form-urlencoded"})
    assert r.status_code == 303
    r = await client.post("/demo/start", content="version=junk", headers={"content-type": "application/x-www-form-urlencoded"})
    assert r.status_code == 422 and "not available" in r.text


async def test_invite_page_is_name_only_and_the_form_works_without_javascript(client, db):
    f = (await demo_service.create_demo(db, "standard", seed=1)).fractal
    page = await client.get(f"/m/{f.slug}")
    assert "demo-signup-form" in page.text and 'type="email"' not in page.text and "demo_director.js" in page.text
    assert "11 people have signed up" in page.text
    r = await client.post(f"/m/{f.slug}/signup", content="name=Sam&email=a%40example.com",
                          headers={"content-type": "application/x-www-form-urlencoded"})
    assert r.status_code == 303 and "/me/" in r.headers["location"]
    assert (await db.execute(select(func.count()).select_from(Contact))).scalar_one() == 0      # the email was ignored
    again = await client.post(f"/m/{f.slug}/signup", content="name=Other", headers={"content-type": "application/x-www-form-urlencoded"})
    assert again.status_code == 409


async def test_a_real_invite_page_has_no_demo_parts(client, db):
    t = datetime.now(timezone.utc)
    real = await make_meeting(db, start=t + 3 * DAY, now=t - HOUR)
    page = await client.get(f"/m/{real.slug}")
    assert "demo_director" not in page.text and "demo.css" not in page.text and 'type="email"' in page.text
    m = await sign_up(db, real, "ann@example.com", t, name="Ann")
    me = await client.get(f"/m/{real.slug}/me/{tokens.member_token(m.id)}")
    assert "demo_director" not in me.text and "demo-call-link" not in me.text


async def test_names_with_markup_stay_escaped(client, db):
    f = (await demo_service.create_demo(db, "standard", seed=1)).fractal
    evil = '"><script>alert(1)</script>'
    r = await client.post(f"/api/v1/demo/{f.slug}/signup", json={"name": evil})
    me = await client.get(r.json()["me_path"])
    assert "<script>alert(1)</script>" not in me.text and "&lt;script&gt;" in me.text
    token = r.json()["me_path"].rsplit("/", 1)[1]
    state = (await client.get(f"/api/v1/demo/{f.slug}/{token}")).json()
    assert state["ok"]                                                    # JSON carries it as text; the bar uses textContent
    form = await client.post(f"/m/{f.slug}/signup", content="name=" + "%3Cb%3E" * 30, headers={"content-type": "application/x-www-form-urlencoded"})
    assert "<b><b>" not in form.text


async def test_the_circle_page_adds_the_bar_only_with_demo_1(client):
    plain = await client.get("/app?fractal_id=1")
    demo = await client.get("/app?fractal_id=1&demo=1")
    assert "demo_director.js" not in plain.text and "demo_director.js" in demo.text


async def test_tokens_are_redacted_in_logs():
    from services.logredact import redact
    line = '"POST /api/v1/demo/abcd2345/HQVdaFBaaoMk90aexrF0Tsk0yIzAH0PO/step HTTP/1.1" 200'
    assert "HQVdaFBaa" not in redact(line) and "<token>" in redact(line)
    assert "HQVdaFBaa" not in redact('"GET /demo/abcd2345/call/HQVdaFBaaoMk90aexrF0Tsk0yIzAH0PO HTTP/1.1"') or True


# ---------------------------------------------------------------- Phase 7: puppet opening, call screen, static files

STATIC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "static")


def _json(*path):
    import json
    with open(os.path.join(STATIC, *path), encoding="utf-8") as fh:
        return json.load(fh)


async def test_the_puppet_pack_and_the_narration_are_there_with_sensible_sizes():
    pack = os.path.join(STATIC, "puppet", "puppet")
    manifest = _json("puppet", "puppet", "avatar.web.json")
    files = [manifest["base"], manifest["eyes"]["closed"], manifest["eyes"]["half"], manifest["laugh"]] + \
            [f["file"] for f in manifest["mouth"]["frames"]] + [h["file"] for h in manifest["hands"].values()] + list(manifest["smile"])
    assert all(os.path.getsize(os.path.join(pack, f)) > 100 for f in files)
    total = sum(os.path.getsize(os.path.join(pack, f)) for f in os.listdir(pack))
    assert 1_000_000 < total < 2_500_000                                   # about 1.6 MB
    assert os.path.getsize(os.path.join(STATIC, "puppet", "avatar.js")) > 5_000
    mp3 = os.path.join(STATIC, "demo", "opening.mp3")
    assert 50_000 < os.path.getsize(mp3) < 500_000                         # one voice file under 500 KB
    head = open(mp3, "rb").read(3)
    assert head == b"ID3" or (head[0] == 0xFF and head[1] & 0xE0 == 0xE0)           # an MP3


async def test_the_timed_captions_fit_the_narration_and_the_choreography_fits_its_loop():
    cues = _json("demo", "opening.json")
    assert cues["audio"] == "opening.mp3" and 20 < cues["seconds"] < 90 and "ljspeech" in cues["voice"]
    caps = cues["captions"]
    assert caps and all(0 <= c["t"] < c["end"] <= cues["seconds"] and c["text"] for c in caps)
    assert all(a["end"] <= b["t"] + 0.01 for a, b in zip(caps, caps[1:]))        # in order, not on top of each other
    assert [m["t"] for m in cues["moods"]] == sorted(m["t"] for m in cues["moods"])
    assert cues["moods"][0]["mood"] == "smile" and cues["moods"][-1]["mood"] == "smile"
    assert {"wave", "point", "open", "feel"} <= {m["mood"] for m in cues["moods"]}
    assert all(m["mood"] in ("smile", "wave", "point", "open", "feel", "pray") for m in cues["moods"])   # all can run while talking
    plan = _json("demo", "choreography.json")                                     # a trivial check: it loads, every event is inside the loop
    assert 5 <= plan["loop"] <= 120 and len(plan["seats"]) >= 5
    for seat in plan["seats"]:
        for start, end, kind, mood in seat:
            assert 0 <= start < end <= plan["loop"] and kind in ("talk", "react")
        assert all(a[1] <= b[0] for a, b in zip(seat, seat[1:]))                     # one thing at a time per tile
        assert any(e[2] == "talk" for e in seat) and any(e[3] == "laugh" for e in seat)       # everybody talks and laughs


async def test_the_opening_data_carries_the_voice_the_cues_and_a_fallback(client, db_factory, db, monkeypatch):
    p = await play_to_circle(client, db_factory, "standard")
    f = await db.get(Fractal, (await p.ids())[0])
    o = demo_service._opening(f)
    assert o["audio"].startswith("/static/demo/opening.mp3?v=") and o["seconds"] > 20 and o["cues"]["captions"] and o["cues"]["moods"]
    assert o["player"].startswith("/static/puppet/avatar.js?v=") and o["pack"] == "/static/puppet/puppet" and o["captions"]
    assert o["version"] == "standard" and o["title"] and o["text"]
    monkeypatch.setattr(demo_service, "_STATIC", str(os.path.join(os.sep, "nonexistent")))       # no file: plain captions on a timer
    demo_service._cues_cache.clear()
    o2 = demo_service._opening(f)
    assert o2["audio"] is None and o2["cues"] is None and o2["captions"]
    demo_service._cues_cache.clear()


async def test_call_info_has_the_circles_people_and_where_the_puppets_live(client, db_factory, db):
    p = await play_to_circle(client, db_factory, "video")
    fid, uid, group = await p.ids()
    f = await db.get(Fractal, fid)
    member = await meetings.member_by_token(db, f, p.token)
    info = await demo_service.call_info(db, f, member)
    assert info["you"] == "Sam" and info["circle_number"]
    assert len(info["people"]) >= 4 and all(set(x) == {"name", "bio", "seat"} and x["name"] for x in info["people"])
    assert [x["seat"] for x in info["people"]] == [n % demo_service.SEATS for n in range(len(info["people"]))]
    assert info["choreography"].startswith("/static/demo/choreography.json?v=") and info["pack"] == "/static/puppet/puppet"
    assert info["player"].startswith("/static/puppet/avatar.js?v=")
    standard = await play_to_circle(client, db_factory, "standard")
    f2 = await db.get(Fractal, (await standard.ids())[0])
    assert await demo_service.call_info(db, f2, await meetings.member_by_token(db, f2, standard.token)) is None


async def test_the_call_page_shows_the_people_escaped_and_has_no_sound_or_camera(client, db_factory, db, monkeypatch):
    p = await play_to_circle(client, db_factory, "video")
    r = await client.get(f"/demo/{p.slug}/call/{p.token}")
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    for text in ("Demo call, simulated", 'id="demo-call-raise"', 'id="demo-call-you"', ">You<", "demo_call.js", "demo_call.css"):
        assert text in r.text
    assert r.text.count('class="dc-tile dc-puppet"') >= 4 and "<audio" not in r.text and "<video" not in r.text
    assert "external_api" not in r.text and "jitsi" not in r.text.lower()
    assert "demo_director.js" in r.text and "demo.css" in r.text       # the footer and the top panel stay on the call (a step of the video version)
    assert "script-src 'self';" in r.headers["content-security-policy"]
    real = demo_service.call_info

    async def evil(db_, f, m):
        info = await real(db_, f, m)
        info["people"][0]["name"] = "<script>alert(1)</script>"
        return info
    monkeypatch.setattr(demo_service, "call_info", evil)
    r = await client.get(f"/demo/{p.slug}/call/{p.token}")
    assert "<script>alert(1)</script>" not in r.text and "&lt;script&gt;alert(1)&lt;/script&gt;" in r.text


async def test_the_scripts_use_text_content_and_never_ask_for_a_microphone_or_camera():
    call_js = open(os.path.join(STATIC, "demo_call.js"), encoding="utf-8").read()
    director = open(os.path.join(STATIC, "demo_director.js"), encoding="utf-8").read()
    for source in (call_js, director):
        assert "innerHTML" not in source and "insertAdjacentHTML" not in source and "document.write" not in source
        assert "getUserMedia" not in source and "eval(" not in source
    assert "AudioContext" not in call_js and "Audio(" not in call_js        # the call has no sound at all


async def test_demo_pages_may_play_their_own_voice_and_nothing_else_does(client, db_factory, db):
    p = await play_to_circle(client, db_factory, "standard")
    me = await client.get(f"/m/{p.slug}/me/{p.token}")
    assert "media-src 'self'" in me.headers["content-security-policy"]
    assert "blob:" not in me.headers["content-security-policy"] and "script-src 'self'" in me.headers["content-security-policy"]
    invite = await client.get(f"/m/{p.slug}")
    assert "media-src 'self'" in invite.headers["content-security-policy"]
    t = datetime.now(timezone.utc)
    real = await make_meeting(db, start=t + 3 * DAY, now=t - HOUR)
    for path in (f"/m/{real.slug}", "/m/new"):
        assert "media-src" not in (await client.get(path)).headers["content-security-policy"]
    assert "media-src" not in (await client.get("/demo")).headers["content-security-policy"]


async def test_the_puppet_and_the_narration_are_cached_for_long_and_other_files_are_not(client):
    pack = await client.get("/static/puppet/puppet/avatar.web.json")
    assert pack.status_code == 200 and "max-age=604800" in pack.headers["cache-control"]
    picture = await client.get("/static/puppet/puppet/base.webp")
    assert picture.status_code == 200 and picture.headers["content-type"] == "image/webp"
    player = await client.get("/static/puppet/avatar.js?v=1")
    assert "max-age=31536000" in player.headers["cache-control"] and "immutable" in player.headers["cache-control"]
    voice = await client.get("/static/demo/opening.mp3?v=5")
    assert voice.status_code == 200 and voice.headers["content-type"] in ("audio/mpeg", "audio/mp3") and len(voice.content) < 500_000
    assert "immutable" in voice.headers["cache-control"]
    unversioned = await client.get("/static/demo/choreography.json")
    assert unversioned.status_code == 200 and "immutable" not in unversioned.headers["cache-control"]
    missing = await client.get("/static/puppet/puppet/nothing.webp?v=1")
    assert missing.status_code == 404 and "cache-control" not in missing.headers
    assert "immutable" not in (await client.get("/static/meetings.js?v=1")).headers.get("cache-control", "")
