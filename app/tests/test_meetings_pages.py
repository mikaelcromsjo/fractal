"""The human pages (/m/...): status codes, escaping, token behaviour, every personal-page screen.

Pages use the real clock, so meetings here are built with the service layer and an injected
`now` (a meeting may be created "in the past" and then advanced by run_schedule), then the
page is fetched through the real FastAPI app.
"""
import json
import re
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from infrastructure.models import Contact, Fractal, FractalMember, Outbox
from meeting_helpers import HOUR, MINUTE, DAY, make_meeting, sign_up
from routers.meeting_pages import js_json
from services import meeting_service as meetings, tokens

pytestmark = pytest.mark.asyncio

XSS_NAME = '"><script>alert(1)</script>'
XSS_DESC = '<img src=x onerror=alert(2)> "><script>alert(3)</script>'


def real_now():
    return datetime.now(timezone.utc).replace(microsecond=0)


def me_path(f, member):
    return f"/m/{f.slug}/me/{tokens.member_token(member.id)}"


def host_path(f):
    return f"/m/{f.slug}/host/{tokens.host_token(f.id)}"


def state_of(html):
    return re.search(r'id="live" data-sig="[^"]*" data-state="(\w+)"', html).group(1)


def body_without_clock(html):
    return re.sub(r'data-now="[^"]*"', "", html)


async def upcoming(db, **kw):
    """A meeting 3 days away (default) with one signed-up, verified person."""
    t = real_now()
    f = await make_meeting(db, start=kw.pop("start", t + 3 * DAY), now=t - 1 * HOUR, **kw)
    m = await sign_up(db, f, "ann@example.com", t - 30 * MINUTE, name="Ann Lee")
    return f, m


async def checkin_meeting(db, **kw):
    """Check-in is open now (starts in 30 minutes)."""
    t = real_now()
    f = await make_meeting(db, start=t + 30 * MINUTE, now=t - 3 * DAY, **kw)
    m = await sign_up(db, f, "ann@example.com", t - 2 * DAY, name="Ann Lee")
    return f, m


async def started_meeting(db):
    """Started a minute ago: Ann and Bob checked in (in a Circle), Cy did not (no_show), Dee said no."""
    t = real_now()
    f = await make_meeting(db, start=t - 1 * MINUTE, now=t - 2 * HOUR, min_participants=1)
    members = {}
    for key in ("ann", "bob", "cy", "dee"):
        members[key] = await sign_up(db, f, f"{key}@example.com", t - 90 * MINUTE, name=key.title() + " Test")
    await meetings.check_in(db, f, members["ann"], "confirm", now=t - 5 * MINUTE)
    await meetings.check_in(db, f, members["bob"], "confirm", now=t - 5 * MINUTE)
    await meetings.check_in(db, f, members["dee"], "decline", now=t - 5 * MINUTE)
    await meetings.run_schedule(db, t)
    await db.refresh(f)
    assert f.status == "open"
    return f, members


# ---------------------------------------------------------------- the host form

async def test_new_page_renders_the_form_without_secrets(client):
    r = await client.get("/m/new")
    assert r.status_code == 200
    assert 'id="create-form"' in r.text and "Set up a meeting" in r.text
    assert 'data-share="telegram"' in r.text            # success view is part of the page
    assert r.headers["referrer-policy"] == "no-referrer"
    assert "script src=\"http" not in r.text            # no external scripts
    assert "coming soon" not in r.text                  # video is switched on (Phase 4)
    assert 'name="video-provider"' in r.text


async def test_new_page_static_files_are_served(client):
    for path in ("/static/meetings.css", "/static/meetings.js", "/static/meeting_new.js", "/static/meeting_invite.js",
                 "/static/meeting_me.js", "/static/meeting_host.js"):
        r = await client.get(path)
        assert r.status_code == 200 and len(r.content) > 100, path


# ---------------------------------------------------------------- invite page

async def test_invite_page_escapes_hostile_name_and_description(client, db):
    f = await make_meeting(db, start=real_now() + DAY, now=real_now(), name=XSS_NAME, description=XSS_DESC)
    r = await client.get(f"/m/{f.slug}")
    assert r.status_code == 200
    assert "<script>alert" not in r.text and "<img src=x" not in r.text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in r.text
    assert "&lt;img src=x onerror=alert(2)&gt;" in r.text
    assert r.text.count("<script") == r.text.count("</script>")     # only our own script tags
    assert "UTC" in r.text                                          # facts are in the HTML, not only in JS


async def test_invite_page_shows_time_signup_and_telegram_button(client, db):
    f = await make_meeting(db, start=real_now() + DAY, now=real_now(), description="About the park")
    html = (await client.get(f"/m/{f.slug}")).text
    assert "About the park" in html
    assert f'datetime="{f.start_date.astimezone(timezone.utc).isoformat()}"' in html
    assert 'class="countdown"' in html
    assert f"/m/{f.slug}/event.ics" in html
    assert 'type="email"' in html and "Sign me up" in html
    assert f"https://t.me/FractalCircleBot?start=fractal_{f.slug}" in html


@pytest.mark.parametrize("slug", ["nonexist", "x", "ABCDEFGH", "a" * 60, "a%20b"])
async def test_invite_page_unknown_slug_is_a_friendly_404(client, slug):
    r = await client.get(f"/m/{slug}")
    assert r.status_code in (404, 405)
    if r.status_code == 404:
        assert "We could not open this page" in r.text
        assert "Traceback" not in r.text and "Error" not in r.text.replace("error", "")


async def test_old_style_fractal_has_no_meeting_page(client, db):
    from domain.slugs import generate_slug
    old = Fractal(name="Old one", description="", start_date=real_now() + DAY, status="waiting", meta={}, slug=generate_slug())
    db.add(old)
    await db.commit()
    assert (await client.get(f"/m/{old.slug}")).status_code == 404


@pytest.mark.parametrize("status,words", [
    ("cancelled", "was cancelled by the host"),
    ("open", "has already started"),
    ("closed", "This meeting is over"),
    ("postponed", "The host is choosing a new time"),
])
async def test_invite_page_states(client, db, status, words):
    f = await make_meeting(db, start=real_now() + DAY, now=real_now())
    f.status = status
    await db.commit()
    r = await client.get(f"/m/{f.slug}")
    assert r.status_code == 200 and words in r.text
    assert ('id="signup-form"' in r.text) == (status == "postponed")     # sign-up stays open while postponed


async def test_signup_form_without_javascript(client, db):
    f = await make_meeting(db, start=real_now() + DAY, now=real_now())
    r = await client.post(f"/m/{f.slug}/signup", content="email=Ann%40Example.com&name=Ann+Lee",
                          headers={"content-type": "application/x-www-form-urlencoded", "x-forwarded-for": "9.9.9.1"})
    assert r.status_code == 200
    assert "Check your email" in r.text and "ann@example.com" in r.text.lower()
    assert 'id="sent-box" class="card accent">' in r.text           # visible, not hidden
    assert "Send again" in r.text                                    # the resend button
    mails = (await db.execute(select(Outbox).where(Outbox.to_address == "ann@example.com"))).scalars().all()
    assert len(mails) == 1
    # "send again" is the same POST; within the hour it sends no second mail (one confirmation mail per unverified address per hour)
    r2 = await client.post(f"/m/{f.slug}/signup", content="email=ann%40example.com&name=Ann+Lee",
                           headers={"content-type": "application/x-www-form-urlencoded", "x-forwarded-for": "9.9.9.1"})
    assert r2.status_code == 200
    db.expire_all()
    assert len((await db.execute(select(Outbox).where(Outbox.to_address == "ann@example.com"))).scalars().all()) == 1


async def test_signup_form_rejects_bad_input_and_hostile_values(client, db):
    f = await make_meeting(db, start=real_now() + DAY, now=real_now())
    hdr = {"content-type": "application/x-www-form-urlencoded", "x-forwarded-for": "9.9.9.2"}
    r = await client.post(f"/m/{f.slug}/signup", content="email=not-an-email&name=x", headers=hdr)
    assert r.status_code == 422 and "does not look right" in r.text
    r = await client.post(f"/m/{f.slug}/signup", content="email=%22%3E%3Cscript%3Ealert(1)%3C%2Fscript%3E%40x.se&name=%22%3E%3Cscript%3E", headers=hdr)
    assert "<script>alert" not in r.text and r.status_code == 422
    assert (await db.execute(select(FractalMember))).first() is None
    r = await client.post("/m/nonexist/signup", content="email=a%40b.se", headers=hdr)
    assert r.status_code == 404


async def test_signup_form_on_closed_meeting(client, db):
    f = await make_meeting(db, start=real_now() + DAY, now=real_now())
    f.status = "cancelled"
    await db.commit()
    r = await client.post(f"/m/{f.slug}/signup", content="email=a%40b.se",
                          headers={"content-type": "application/x-www-form-urlencoded", "x-forwarded-for": "9.9.9.3"})
    assert r.status_code == 409 or "closed" in r.text


# ---------------------------------------------------------------- calendar and verify

async def test_event_ics_alias_matches_the_api_file(client, db):
    f = await make_meeting(db, start=real_now() + DAY, now=real_now())
    page = await client.get(f"/m/{f.slug}/event.ics")
    api = await client.get(f"/api/v1/meetings/{f.slug}/event.ics")
    assert page.status_code == 200 and page.headers["content-type"].startswith("text/calendar")
    strip = lambda text: re.sub(r"DTSTAMP:\S+", "", text)
    assert strip(page.text) == strip(api.text)
    assert page.text.startswith("BEGIN:VCALENDAR") and f"UID:{f.slug}@" in page.text
    assert (await client.get("/m/nonexist/event.ics")).status_code == 404


async def test_verify_link_in_the_mail_points_to_a_web_page(client, db):
    f = await make_meeting(db, start=real_now() + 3 * DAY, now=real_now())
    await meetings.signup_email(db, f, "ann@example.com", "Ann")
    mail = (await db.execute(select(Outbox))).scalars().first()
    link = re.search(r"https://fractal\.example(/m/\w+/verify/[\w.-]+)", mail.body_text)
    assert link, mail.body_text
    assert "/api/" not in link.group(1)
    r = await client.get(link.group(1))
    assert r.status_code == 200 and "You're in" in r.text
    assert re.search(rf'href="/m/{f.slug}/me/[\w-]+"', r.text)           # leads on to the personal page
    assert r.headers["cache-control"] == "no-store" and r.headers["referrer-policy"] == "no-referrer"
    contact = (await db.execute(select(Contact))).scalars().first()
    await db.refresh(contact)
    assert contact.verified_at is not None
    again = await client.get(link.group(1))                                # safe to open twice
    assert again.status_code == 200
    bad = await client.get(link.group(1)[:-3] + "xyz")
    assert bad.status_code == 404 and "We could not open this page" in bad.text


# ---------------------------------------------------------------- personal page: tokens

async def test_wrong_token_and_unknown_slug_look_the_same(client, db):
    f, m = await upcoming(db)
    good = me_path(f, m)
    bad_token = await client.get(f"/m/{f.slug}/me/{'x' * 32}")
    bad_slug = await client.get(f"/m/nonexist/me/{good.rsplit('/', 1)[1]}")
    host_as_member = await client.get(f"/m/{f.slug}/me/{tokens.host_token(f.id)}")
    for r in (bad_token, bad_slug, host_as_member):
        assert r.status_code == 404
        assert "We could not open this page" in r.text
    assert body_without_clock(bad_token.text) == body_without_clock(bad_slug.text) == body_without_clock(host_as_member.text)
    assert f.slug not in bad_token.text and "token" not in bad_token.text.lower()
    assert bad_token.headers["cache-control"] == "no-store"


async def test_member_token_does_not_open_the_host_page_or_another_meeting(client, db):
    f, m = await upcoming(db)
    other, _ = await upcoming(db)
    member_token = tokens.member_token(m.id)
    assert (await client.get(f"/m/{f.slug}/host/{member_token}")).status_code == 404
    assert (await client.get(f"/m/{other.slug}/me/{member_token}")).status_code == 404
    assert (await client.get(f"/m/{f.slug}/host/short")).status_code == 404


async def test_personal_page_headers_and_no_token_leak_in_links(client, db):
    f, m = await upcoming(db)
    r = await client.get(me_path(f, m))
    assert r.status_code == 200
    assert r.headers["cache-control"] == "no-store"
    assert r.headers["referrer-policy"] == "no-referrer"
    assert "noindex" in r.headers["x-robots-tag"] and 'name="robots"' in r.text
    assert 'name="referrer" content="no-referrer"' in r.text


# ---------------------------------------------------------------- personal page: every screen

async def test_screen_before_checkin_opens(client, db):
    f, m = await upcoming(db)
    r = await client.get(me_path(f, m))
    assert state_of(r.text) == "before"
    assert "You are signed up" in r.text and "Check-in opens" in r.text and 'class="countdown"' in r.text
    assert "/confirm" not in r.text and "btn-huge" not in r.text      # the button only exists inside the window


async def test_screen_checkin_open_has_one_huge_button(client, db):
    f, m = await checkin_meeting(db)
    r = await client.get(me_path(f, m))
    assert state_of(r.text) == "checkin"
    assert "btn-huge" in r.text and r.text.count("btn-huge") == 1
    assert f'action="/m/{f.slug}/me/{tokens.member_token(m.id)}/confirm"' in r.text
    assert "I can&#39;t make it" in r.text or "I can't make it" in r.text
    assert 'class="countdown"' in r.text


async def test_check_in_buttons_work_without_javascript(client, db):
    f, m = await checkin_meeting(db)
    path = me_path(f, m)
    r = await client.post(path + "/confirm")
    assert r.status_code == 303 and r.headers["location"] == path
    assert state_of((await client.get(path)).text) == "waiting"
    r = await client.post(path + "/decline")
    assert r.status_code == 303
    page = await client.get(path)
    assert state_of(page.text) == "declined" and "Changed your mind" in page.text
    r = await client.post(path + "/confirm")
    assert state_of((await client.get(path)).text) == "waiting"
    # wrong token: friendly page, nothing changes
    assert (await client.post(f"/m/{f.slug}/me/{'y' * 32}/confirm")).status_code == 404


async def test_check_in_form_outside_the_window_just_shows_the_page(client, db):
    f, m = await upcoming(db)
    r = await client.post(me_path(f, m) + "/confirm")
    assert r.status_code == 303
    await db.refresh(m)
    assert m.status == "signed_up"
    assert state_of((await client.get(me_path(f, m))).text) == "before"


async def test_screen_waiting_room_has_countdown_and_phase3_slots(client, db):
    f, m = await checkin_meeting(db)
    await meetings.check_in(db, f, m, "confirm")
    html = (await client.get(me_path(f, m))).text
    assert state_of(html) == "waiting"
    assert "You are checked in" in html and 'class="countdown"' in html
    assert 'id="waiting-howto"' in html and 'id="waiting-practice"' in html      # placeholders for Phase 3


async def test_screen_started_shows_circle_names_deadline_and_open_button(client, db):
    f, members = await started_meeting(db)
    html = (await client.get(me_path(f, members["ann"]))).text
    assert state_of(html) == "started"
    assert "Your Circle: 1 of 1" in html and "Bob" in html and "Bob Test" not in html   # first names only
    assert "This round ends" in html and 'class="countdown"' in html
    assert 'id="open-circle"' in html and f'href="/app?fractal_id={f.id}"' in html
    user_row = (await db.execute(select(FractalMember).where(FractalMember.id == members["ann"].id))).scalar_one()
    from infrastructure.models import User
    user = await db.get(User, user_row.user_id)
    assert f'data-web-id="{user.telegram_id}"' in html and user.telegram_id.startswith("email-")
    assert 'id="video-slot"' in html                                                     # empty here: this meeting has no video


async def test_screen_declined_and_no_show_after_the_start(client, db):
    f, members = await started_meeting(db)
    dee = (await client.get(me_path(f, members["dee"]))).text
    cy = (await client.get(me_path(f, members["cy"]))).text
    assert state_of(dee) == "declined" and "cannot come" in dee
    assert state_of(cy) == "no_show" and "did not check in" in cy
    assert "Open my Circle" not in dee and "Open my Circle" not in cy


async def test_screen_postponed_and_cancelled_and_over(client, db):
    t = real_now()
    f = await make_meeting(db, start=t - 1 * MINUTE, now=t - 2 * HOUR)           # nobody checks in
    m = await sign_up(db, f, "ann@example.com", t - 90 * MINUTE)
    await meetings.run_schedule(db, t)
    html = (await client.get(me_path(f, m))).text
    assert state_of(html) == "postponed" and "choosing a new time" in html
    await meetings.cancel(db, f)
    html = (await client.get(me_path(f, m))).text
    assert state_of(html) == "cancelled" and "cancelled this meeting" in html
    f2, members = await started_meeting(db)
    f2.status = "closed"
    await db.commit()
    html = (await client.get(me_path(f2, members["ann"]))).text
    assert state_of(html) == "over" and "This meeting is over" in html and "See the result" in html


async def test_personal_page_escapes_names(client, db):
    t = real_now()
    f = await make_meeting(db, start=t + 30 * MINUTE, now=t - 3 * DAY, name=XSS_NAME, description=XSS_DESC)
    m = await sign_up(db, f, "ann@example.com", t - 2 * DAY, name='"><script>alert(9)</script> Lee')
    html = (await client.get(me_path(f, m))).text
    assert "<script>alert" not in html
    assert html.count("<script") == html.count("</script>")


async def test_personal_page_add_email_form_only_when_there_is_no_email(client, db):
    f, m = await upcoming(db)
    assert 'id="email-form"' not in (await client.get(me_path(f, m))).text       # signed up with email already
    from services import meeting_service as ms
    r = await ms.signup_telegram(db, f, "777000111", "Tg Person")
    assert 'id="email-form"' in (await client.get(me_path(f, r.member))).text


# ---------------------------------------------------------------- opening the link verifies the email

async def test_opening_the_personal_link_verifies_the_email_once(client, db):
    t = real_now()
    f = await make_meeting(db, start=t + 3 * DAY, now=t - 1 * HOUR)
    m = (await meetings.signup_email(db, f, "ann@example.com", "Ann")).member
    contact = (await db.execute(select(Contact))).scalars().first()
    assert contact.verified_at is None
    assert (await client.get(me_path(f, m))).status_code == 200
    await db.refresh(contact)
    assert contact.verified_at is not None
    first = contact.verified_at
    await client.get(me_path(f, m))
    await db.refresh(contact)
    assert contact.verified_at == first                                         # not overwritten


async def test_auto_verify_service_rules(db, telegram):
    t = real_now()
    f = await make_meeting(db, start=t + 3 * DAY, now=t - 1 * HOUR)
    email_member = (await meetings.signup_email(db, f, "ann@example.com", "Ann")).member
    assert await meetings.auto_verify(db, email_member, now=t) is True
    assert await meetings.auto_verify(db, email_member, now=t) is False         # nothing left to do
    tg = (await meetings.signup_telegram(db, f, "777000222", "Tg")).member
    assert await meetings.auto_verify(db, tg) is False                          # Telegram link proves nothing about an inbox
    # a Telegram person's added address is NOT verified by opening the page
    await meetings.add_email(db, f, tg, "tg@example.com")
    assert await meetings.auto_verify(db, tg) is False
    contact = (await db.execute(select(Contact).where(Contact.address == "tg@example.com"))).scalars().first()
    assert contact.verified_at is None


# ---------------------------------------------------------------- add email (Telegram people)

async def test_add_email_sends_a_verify_mail_by_email_only(db, telegram):
    t = real_now()
    f = await make_meeting(db, start=t + 3 * DAY, now=t - 1 * HOUR)
    tg = (await meetings.signup_telegram(db, f, "777000333", "Tg")).member
    telegram.sent.clear()
    assert await meetings.add_email(db, f, tg, "Tg@Example.com") is True
    mail = (await db.execute(select(Outbox).where(Outbox.to_address == "tg@example.com"))).scalars().all()
    assert len(mail) == 1 and "/m/" in mail[0].body_text and "/verify/" in mail[0].body_text
    assert telegram.sent == []                                                   # the verify link never goes over Telegram
    with pytest.raises(meetings.Invalid):
        await meetings.add_email(db, f, tg, "nope")


async def test_add_email_never_attaches_someone_elses_address(db, telegram):
    t = real_now()
    f = await make_meeting(db, start=t + 3 * DAY, now=t - 1 * HOUR)
    ann = (await meetings.signup_email(db, f, "ann@example.com", "Ann")).member
    tg = (await meetings.signup_telegram(db, f, "777000444", "Tg")).member
    assert await meetings.add_email(db, f, tg, "ann@example.com") is False
    contacts = (await db.execute(select(Contact).where(Contact.address == "ann@example.com"))).scalars().all()
    assert len(contacts) == 1 and contacts[0].user_id == ann.user_id


async def test_add_email_api_answers_the_same_for_any_address(client, db):
    t = real_now()
    f = await make_meeting(db, start=t + 3 * DAY, now=t - 1 * HOUR)
    await meetings.signup_email(db, f, "ann@example.com", "Ann")
    tg = (await meetings.signup_telegram(db, f, "777000555", "Tg")).member
    url = f"/api/v1/meetings/{f.slug}/me/{tokens.member_token(tg.id)}/email"
    a = await client.post(url, json={"email": "ann@example.com"}, headers={"x-forwarded-for": "8.8.8.1"})
    b = await client.post(url, json={"email": "new@example.com"}, headers={"x-forwarded-for": "8.8.8.1"})
    assert a.status_code == b.status_code == 200 and a.json() == b.json()
    assert (await client.post(url, json={"email": "bad"}, headers={"x-forwarded-for": "8.8.8.1"})).status_code == 422
    assert (await client.post(f"/api/v1/meetings/{f.slug}/me/{'z' * 32}/email", json={"email": "a@b.se"})).status_code == 403


# ---------------------------------------------------------------- host page

async def test_host_page_shows_counts_people_and_schedule(client, db):
    f, members = await started_meeting(db)
    f.status = "waiting"            # look at it before the start instead
    await db.commit()
    html = (await client.get(host_path(f))).text
    assert "Host page" in html and "ann@example.com" in html                      # the host sees emails
    assert "signed up" in html and "checked in" in html
    assert "Messages we send" in html and "Reminder: 3 days before" in html
    assert 'data-host="start"' in html and "data-confirm=" in html and 'data-host="cancel"' in html
    assert 'data-host="postpone"' in html and 'data-host="message"' in html
    r = await client.get(host_path(f))
    assert r.headers["cache-control"] == "no-store" and r.headers["referrer-policy"] == "no-referrer"


async def test_host_page_wrong_token_is_the_same_friendly_404(client, db):
    f, m = await upcoming(db)
    wrong = await client.get(f"/m/{f.slug}/host/{'q' * 32}")
    unknown = await client.get(f"/m/nonexist/host/{tokens.host_token(f.id)}")
    assert wrong.status_code == unknown.status_code == 404
    assert body_without_clock(wrong.text) == body_without_clock(unknown.text)
    assert "ann@example.com" not in wrong.text


async def test_host_page_escapes_hostile_input_and_hides_actions_when_over(client, db):
    t = real_now()
    f = await make_meeting(db, start=t + 3 * DAY, now=t - 1 * HOUR, name=XSS_NAME, description=XSS_DESC)
    await sign_up(db, f, "evil@example.com", t, name='<script>alert(5)</script>')
    html = (await client.get(host_path(f))).text
    assert "<script>alert" not in html and html.count("<script") == html.count("</script>")
    assert "&lt;script&gt;alert(5)&lt;/script&gt;" in html
    await meetings.cancel(db, f)
    html = (await client.get(host_path(f))).text
    assert "Cancelled" in html and 'data-host="start"' not in html


async def test_host_actions_through_the_api_still_work_with_the_page_links(client, db):
    f, m = await checkin_meeting(db)
    path = f"/api/v1/meetings/{f.slug}/host/{tokens.host_token(f.id)}"
    r = await client.post(path + "/cancel")
    assert r.status_code == 200
    assert "Cancelled" in (await client.get(host_path(f))).text


# ---------------------------------------------------------------- small pieces

def test_js_json_cannot_close_a_script_tag():
    out = js_json({"name": "</script><script>alert(1)</script>", "a": "<!--", "amp": "&"})
    assert "<" not in out and ">" not in out and "&" not in out
    assert json.loads(out)["name"] == "</script><script>alert(1)</script>"


def test_ui_state_is_total():
    """Every combination of meeting status / person status gives one known screen."""
    for status in ("waiting", "checkin", "postponed", "open", "closed", "cancelled"):
        for person in ("signed_up", "confirmed", "declined", "no_show"):
            for circle in (None, {"group_id": 1, "round_level": 1}):
                for can in (True, False):
                    view = {"meeting": {"status": status, "start_at": "x"}, "person": {"status": person, "has_email": True},
                            "checkin": {"can_confirm": can, "can_decline": can}, "circle": circle}
                    assert meetings.ui_state(view) in meetings.UI_STATES


# ---------------------------------------------------------------- entry points that lead to the new form

async def test_landing_and_dashboard_lead_to_the_new_form(client):
    landing = (await client.get("/")).text
    assert landing.count('href="/m/new"') == 2 and 'href="/app" class="btn btn-primary"' not in landing
    app_page = await client.get("/app")
    assert app_page.status_code == 200
    assert 'href="/m/new"' in app_page.text                      # replaces the old create form
    assert "web-create-btn" not in app_page.text and "web-join-btn" in app_page.text   # joining by id still there


async def test_host_form_payload_is_accepted_by_the_api(client, jitsi):
    """Exactly the shape static/meeting_new.js sends (video choice, opening optional). Jitsi must be configured."""
    start = (real_now() + 2 * DAY).astimezone(timezone(timedelta(hours=1))).isoformat()
    body = {"name": "From the form", "description": "", "start_at": start, "round_time": 4320, "group_size": 5,
            "reminders": [20160, 4320, 60], "min_participants": 4,
            "video": {"provider": "jitsi", "rounds": 2}, "opening": {"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "minutes": 10, "kind": "recorded"}}
    r = await client.post("/api/v1/meetings/", json=body, headers={"x-forwarded-for": "7.7.7.7"})
    assert r.status_code == 201, r.text
    slug = r.json()["slug"]
    page = await client.get(f"/m/{slug}")
    assert page.status_code == 200 and "From the form" in page.text
    off = dict(body, video={"provider": "none", "rounds": "all"}, opening={"url": None, "minutes": 0}, reminders=[60])
    assert (await client.post("/api/v1/meetings/", json=off, headers={"x-forwarded-for": "7.7.7.7"})).status_code == 201


def test_human_left_matches_the_script_wording():
    from routers.meeting_pages import human_left
    t = datetime(2027, 1, 1, 12, 0, tzinfo=timezone.utc)
    at = lambda **kw: (t + timedelta(**kw)).isoformat()
    assert human_left(at(days=3, hours=4), t) == "3 days 4 hours"
    assert human_left(at(days=1, hours=1), t) == "1 day 1 hour"
    assert human_left(at(hours=2, minutes=5), t) == "2 hours 5 min"
    assert human_left(at(minutes=12, seconds=7), t) == "12:07"
    assert human_left(at(seconds=-30), t) == "0:00" and human_left(None, t) == ""


async def test_countdown_is_readable_before_any_script_runs(client, db):
    f, m = await checkin_meeting(db)
    html = (await client.get(me_path(f, m))).text
    span = re.search(r'<span class="countdown"[^>]*>([^<]*)</span>', html).group(1)
    assert re.fullmatch(r"\d+:\d\d", span), span
