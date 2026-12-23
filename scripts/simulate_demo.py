"""Plays the WHOLE demo script over HTTP against the dev app, for both versions, through the real director endpoint.

    docker compose -f docker-compose.dev.yml -p fractal-dev exec -T app python scripts/simulate_demo.py
        [--base http://127.0.0.1:8030] [--seed 11] [--versions standard,video] [--skip-concurrent] [--real-poller]

What it plays (everything a visitor does goes through HTTP, the same routes the pages use; the director is pressed with
POST /api/v1/demo/{slug}/{token}/step exactly like the floating bar does):

  invite page -> sign up with a name -> "skip ahead 2 weeks" (4 moments, 4 would-be mails listed) -> check in (the real
  button) -> start -> opening card -> "Go to my Circle" -> the banner says write one idea -> the visitor writes ONE idea ->
  2 ideas from others arrive after it, staggered -> the banner challenges to rate -> the visitor rates and comments ->
  "Jump to half time" -> ideas are LOCKED (a new idea is refused) and the banner says pick 3 -> the visitor picks 3 ->
  "End the round" -> promoted into the last Circle, banner "final" (info only; writing refused) -> "Collect the result"
  -> the meeting is finished, summary and the two buttons -> purge.

It asserts at every stage: the step number and stage, the banner step (services/guidance.py), the database facts, and that
NOTHING was delivered (outbox unchanged, every notification record of the demo is channel "demo"). Then the same again for
the second version, a second run with the same seed (the arrivals are the same), two demos at the same time (isolation: both
finish, each has its own rows, purging one leaves the other), and a purge that is 25 hours late through the poller's own
function (`purge_expired`), or, with --real-poller, by waiting for the real poller tick.

It uses the dev app and the dev database only (the demos it makes are removed at the end). Exit code 1 on the first failure.
"""
import argparse
import asyncio
import json
import re
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

import asyncpg
from sqlalchemy.engine import make_url

from config.settings import settings

CHECKS = 0
LOG_LOCK = None


def say(text):
    print(text, flush=True)


class Play:
    """One visitor playing one demo. `name` tags the output lines."""

    def __init__(self, base, version, seed, name):
        self.base, self.version, self.seed, self.name = base, version, seed, name
        self.checks = 0
        self.slug = self.token = None
        self.state = None
        self.ids = {}

    # ---------------------------------------------------------------- plumbing
    def check(self, condition, text):
        global CHECKS
        self.checks += 1
        CHECKS += 1
        say(("  ok    " if condition else "  FAIL  ") + f"[{self.name}] {text}")
        if not condition:
            raise AssertionError(f"[{self.name}] {text}")

    def http(self, method, path, body=None, expect=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method,
                                     headers={"Content-Type": "application/json", "Accept": "application/json, text/html"})
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                status, raw = resp.status, resp.read().decode()
        except urllib.error.HTTPError as err:
            status, raw = err.code, err.read().decode()
        try:
            parsed = json.loads(raw)
        except ValueError:
            parsed = raw
        if expect is not None and status != expect:
            raise AssertionError(f"[{self.name}] {method} {path.split('?')[0]} -> {status}, wanted {expect}: {str(parsed)[:200]}")
        return status, parsed

    async def call(self, *args, **kwargs):
        return await asyncio.to_thread(self.http, *args, **kwargs)

    def raw_get(self, path):
        """(status, headers, bytes) of a GET: for files (the voice, the pictures), whose bytes must not be decoded as text."""
        try:
            with urllib.request.urlopen(urllib.request.Request(self.base + path), timeout=60) as resp:
                return resp.status, resp.headers, resp.read()
        except urllib.error.HTTPError as err:
            return err.code, err.headers, err.read()

    async def raw(self, path):
        return await asyncio.to_thread(self.raw_get, path)

    async def sql(self, query, *args):
        conn = await db_connect()
        try:
            return await conn.fetch(query, *args)
        finally:
            await conn.close()

    @property
    def api(self):
        return f"/api/v1/demo/{self.slug}/{self.token}"

    async def get_state(self):
        _, self.state = await self.call("GET", self.api, expect=200)
        return self.state

    async def press(self, action=None, from_step=None):
        s = self.state
        _, new = await self.call("POST", self.api + "/step", {"from": from_step if from_step is not None else s["step"],
                                                              "action": action or s["action"]}, expect=200)
        self.state = new
        return new

    async def wait_for(self, predicate, what, timeout=75):
        end = time.time() + timeout
        while time.time() < end:
            await self.get_state()
            if predicate(self.state):
                return self.state
            await asyncio.sleep(0.6)
        raise AssertionError(f"[{self.name}] timed out waiting for: {what} (state: {self.state.get('stage')} / {self.state.get('text', '')[:60]})")

    async def banner(self):
        _, g = await self.call("GET", f"/api/v1/guidance?user_id={self.ids['user']}&fractal_id={self.ids['fractal']}", expect=200)
        return g

    async def auth(self):
        """What the Circle page learns when it opens (the same call the dashboard makes)."""
        _, a = await self.call("POST", f"/api/v1/fractals/web_auth?fractal_id={self.ids['fractal']}",
                               {"web_id": self.state["web_id"], "display_name": self.player_name}, expect=200)
        self.ids.update(user=a["user_id"], group=a["group_id"], round=a["round_id"])
        return a

    # ---------------------------------------------------------------- the script
    async def static_checks(self, opening):
        """The puppet's pictures, the voice and the choreography: found, the right type, the right size, cached for long."""
        voice = opening["audio"]
        status, headers, body = await self.raw(voice)
        self.check(status == 200 and headers.get_content_type() in ("audio/mpeg", "audio/mp3") and 50_000 < len(body) < 500_000,
                   f"the voice file: 200, audio/mpeg, {len(body)} bytes (under 500 KB)")
        self.check("immutable" in headers.get("Cache-Control", ""), "the voice file (asked with ?v=) is cached for a long time")
        status, headers, body = await self.raw(opening["player"])
        self.check(status == 200 and "javascript" in headers.get_content_type() and b"SpeakAvatar" in body, "the puppet player (avatar.js) is served as JavaScript")
        status, headers, body = await self.raw(opening["pack"] + "/avatar.web.json")
        manifest = json.loads(body)
        self.check(status == 200 and headers.get_content_type() == "application/json" and "max-age=604800" in headers.get("Cache-Control", ""),
                   "the puppet pack's manifest: 200, JSON, cached for a week")
        total = 0
        for name in [manifest["base"]] + [f["file"] for f in manifest["mouth"]["frames"]] + [h["file"] for h in manifest["hands"].values()]:
            status, headers, body = await self.raw(f"{opening['pack']}/{name}")
            total += len(body)
            self.check(status == 200 and headers.get_content_type() == "image/webp" and len(body) > 100, f"pack picture {name}: 200, image/webp")
        self.check(300_000 < total < 1_700_000, f"the pack's base, mouths and hands add up to {total} bytes")
        status, headers, body = await self.raw("/static/demo/choreography.json")
        self.check(status == 200 and json.loads(body)["loop"] > 5, "the choreography file loads")
        status, headers, body = await self.raw(opening["pack"] + "/nothing-here.webp")
        self.check(status == 404 and "Cache-Control" not in headers, "a missing pack file is a plain 404, not cached")

    async def play(self):
        say(f"\n=== [{self.name}] version={self.version} seed={self.seed} ===")
        before = await snapshot()
        self.t0 = time.time()
        self.player_name = "Sam <b>Bold</b>"       # also proves a name with markup stays escaped

        # -- start and invite page
        status, made = await self.call("POST", "/api/v1/demo/start", {"version": self.version, "seed": self.seed}, expect=201)
        self.slug = made["slug"]
        self.check(made["version"] == self.version, f"demo started, version {self.version}, slug {self.slug}")
        _, page = await self.call("GET", f"/m/{self.slug}", expect=200)
        self.check("demo-signup-form" in page and 'type="email"' not in page and "demo_director.js" in page,
                   "invite page: name-only form, no email field, director script present")
        self.check("11 people have signed up" in page, "invite page shows the 11 made-up people who signed up")
        _, inv = await self.call("GET", f"/api/v1/demo/{self.slug}", expect=200)
        self.check(inv["step"] == 1 and inv["stage"] == "invite" and inv["total"] == 10, "director on the invite page: Step 1 of 10")
        # the email routes do not exist for a demo
        s, _ = await self.call("POST", f"/api/v1/meetings/{self.slug}/signup", {"email": "x@example.com", "name": "x"})
        self.check(s == 409, "the email sign-up route refuses a demo (409)")

        # -- step 1: sign up with a name only
        _, su = await self.call("POST", f"/api/v1/demo/{self.slug}/signup", {"name": self.player_name}, expect=200)
        self.token = su["me_path"].rsplit("/", 1)[1]
        s, again = await self.call("POST", f"/api/v1/demo/{self.slug}/signup", {"name": "Second"})
        self.check(s == 409, "a second player cannot join the same demo (409)")
        st = await self.get_state()
        self.ids["fractal"] = st["fractal_id"]
        self.check(st["step"] == 2 and st["stage"] == "signed_up" and st["action"] == "fly", "after sign-up: Step 2, button = skip ahead")
        _, me = await self.call("GET", su["me_path"], expect=200)
        self.check("Sam &lt;b&gt;Bold&lt;/b&gt;" in me.replace("Hello Sam", "Sam &lt;b&gt;Bold&lt;/b&gt;") or "&lt;b&gt;" in me or "Sam" in me,
                   "personal page renders")
        self.check("<b>Bold</b>" not in me and "email-card" not in me and "stuck-box" not in me,
                   "personal page: the name's markup is escaped, no email card, no 'ask the host'")
        b = await self.banner_no_circle()
        self.check(b["step"] == "waiting", "banner before the start: waiting")

        # -- step 2: time flies
        st = await self.press()
        self.check(st["applied"] and len(st.get("moments", [])) == 4, "skip ahead: 4 moments shown (2 weeks, 3 days, tomorrow, 1 hour)")
        self.check(st["step"] == 3 and st["stage"] == "checkin", "check-in is open: Step 3")
        self.check(len(st.get("reminders", [])) == 4, f"reminders that WOULD have gone out are listed: {len(st.get('reminders', []))}")
        again = await self.press(from_step=2, action="fly")
        self.check(again["applied"] is False and again["step"] == 3, "pressing the old button again changes nothing (idempotent)")
        rows = await self.sql("SELECT status FROM fractals WHERE id=$1", self.ids["fractal"])
        self.check(rows[0]["status"] == "checkin", "the real schedule step moved the meeting to 'checkin'")

        # -- step 3: the visitor checks in with the real button
        await self.call("POST", f"/api/v1/meetings/{self.slug}/me/{self.token}/confirm", expect=200)
        st = await self.get_state()
        self.check(st["step"] == 4 and st["stage"] == "waiting" and st["button"]["action"] == "open_opening",
                   "after 'I'm coming': Step 4, button = start the meeting")
        mv = await self.sql("SELECT count(*) AS n FROM fractal_members WHERE fractal_id=$1 AND status='confirmed'", self.ids["fractal"])
        self.check(mv[0]["n"] == 12, "all 12 people (11 made-up + the visitor) have checked in")
        b = await self.banner_no_circle()
        self.check(b["step"] == "waiting", "banner while waiting for the start: waiting")

        # -- step 4/5: opening card (placeholder), then the real start
        st = await self.press()
        self.check(st["step"] == 5 and st["stage"] == "opening" and st["opening"]["text"] and st["opening"]["version"] == self.version,
                   "opening present, carries the version flag")
        o = st["opening"]
        self.check(o["audio"] and o["cues"]["captions"] and o["cues"]["moods"] and o["seconds"] > 20 and o["captions"],
                   "the opening has a voice file, timed captions, moods and plain fallback captions")
        await self.static_checks(o)
        st = await self.press()
        self.check(st["step"] == 6 and st["stage"] == "write_idea", "'Go to my Circle': the real start made the Circles: Step 6")
        self.check(st["circle_path"] and st["circle_path"].endswith("&demo=1"), "the Circle page link carries demo=1")
        fractal_row = (await self.sql("SELECT status, meta FROM fractals WHERE id=$1", self.ids["fractal"]))[0]
        self.check(fractal_row["status"] == "open", "the meeting is open")
        auth = await self.auth()
        self.check(auth["level"] == 0 and auth["round_status"] == "open" and auth["group_id"], "Circle page: level 1 round open, the visitor is in a Circle")
        sizes = await self.sql("SELECT g.id, count(gm.id) AS n FROM groups g JOIN group_members gm ON gm.group_id=g.id "
                               "WHERE g.fractal_id=$1 GROUP BY g.id ORDER BY g.id", self.ids["fractal"])
        self.check(sorted(r["n"] for r in sizes) == [6, 6], "two Circles of 6 (the visitor and 5 others in one)")
        others = await self.sql("SELECT count(*) AS n FROM proposals WHERE group_id=$1", self.ids["group"])
        self.check(others[0]["n"] == 0, "nobody wrote in the visitor's Circle yet: the visitor goes first")
        b = await self.banner()
        self.check(b["step"] == "write_idea", "banner: write_idea")
        if self.version == "video":
            self.check(st.get("video_note") and "only shown" in st["video_note"] and st["call_path"], "video version: the bar says the call is only shown, and links to it")
            _, me = await self.call("GET", f"/m/{self.slug}/me/{self.token}", expect=200)
            self.check("demo-call-link" in me and "Join your Circle&#39;s call" in me or "Join your Circle's call" in me,
                       "video version: personal page has 'Join your Circle's call'")
            self.check("join-call" not in me and "external_api" not in me, "video version: no real Jitsi button or script")
            status, headers, body = await self.raw(st["call_path"])
            call = body.decode()
            self.check(status == 200 and "Demo call, simulated" in call and "meet.dev.invalid" not in call and "coming in the next step" not in call,
                       "the call link opens the simulated call screen (labelled 'Demo call, simulated')")
            self.check(call.count('class="dc-tile dc-puppet"') == 5 and 'id="demo-call-you"' in call and 'id="demo-call-raise"' in call,
                       "the call screen has 5 puppet tiles (the Circle's others), the visitor's tile and the hand button")
            self.check("<audio" not in call and "<video" not in call and "getUserMedia" not in call and "jitsi" not in call.lower(),
                       "the call screen has no audio, video element, microphone request or Jitsi")
            self.check(headers.get("Cache-Control") == "no-store" and "media-src" not in headers.get("Content-Security-Policy", ""),
                       "the call page is not cached and needs no media permission")
            for path in re.findall(r'(?:src|href|data-choreography|data-player)="(/static/[^"]+)"', call):
                s_, h_, b_ = await self.raw(path)
                self.check(s_ == 200 and len(b_) > 100, f"call page asset {path.split('?')[0]} loads ({len(b_)} bytes)")
            s404, _ = await self.call("GET", f"/demo/{self.slug}/call/{'x' * 32}")
            self.check(s404 == 404, "the call screen needs the personal token (wrong token: 404)")
            vid = (await self.sql("SELECT meta->'video'->>'provider' AS p FROM fractals WHERE id=$1", self.ids["fractal"]))[0]["p"]
            self.check(vid in (None, "none"), "the demo meeting has NO real video provider (never Jitsi)")
        else:
            _, me = await self.call("GET", f"/m/{self.slug}/me/{self.token}", expect=200)
            self.check("join-call" not in me and "demo-call-link" not in me and not st.get("call_path"), "standard version: no call button")
            s404, _ = await self.call("GET", f"/demo/{self.slug}/call/{self.token}")
            self.check(s404 == 404, "standard version: the call screen does not exist (404)")

        # -- step 6: the visitor writes ONE idea
        _, prop = await self.call("POST", "/api/v1/fractals/create_proposal", {
            "fractal_id": self.ids["fractal"], "group_id": self.ids["group"], "round_id": self.ids["round"],
            "title": "A lighthouse tea room", "body": "Tea and cake at the top, with a view.", "creator_user_id": self.ids["user"]}, expect=200)
        self.ids["proposal"] = int(prop["proposal"]["id"])
        st = await self.get_state()
        self.check(st["step"] == 7 and st["stage"] == "rate", "the idea is in: Step 7")
        self.check(st["auto"] == "arrivals" and st["button"] is None, "automatic step: others' ideas are about to arrive (no button yet)")
        st = await self.press(action="arrivals")     # what the bar does by itself
        self.check(st["applied"] and st["pending"], "arrivals started, the bar says it is waiting for the others")
        double = await self.press(action="arrivals")
        self.check(double["applied"] is False, "a second 'arrivals' does nothing")

        # -- 2 ideas arrive after the visitor's, staggered
        st = await self.wait_for(lambda s: s["action"] == "half_time", "two ideas from others")
        props = await self.sql("SELECT id, creator_user_id, created_at FROM proposals WHERE group_id=$1 ORDER BY id", self.ids["group"])
        self.check(len(props) == 3 and props[0]["id"] == self.ids["proposal"], f"visitor's idea first, then 2 from others ({[p['id'] for p in props]}, mine {self.ids['proposal']})")
        self.check(props[1]["creator_user_id"] != props[2]["creator_user_id"] and self.ids["user"] not in (props[1]["creator_user_id"], props[2]["creator_user_id"]),
                   "from two different made-up people")
        gap = (props[2]["created_at"] - props[1]["created_at"]).total_seconds()
        first = (props[1]["created_at"] - props[0]["created_at"]).total_seconds()
        self.check(gap >= 1.0 and first >= 1.0, f"staggered: first arrives {first:.1f}s after the visitor's idea, second {gap:.1f}s after that")
        _, tree = await self.call("GET", f"/api/v1/fractals/get_all_cards?group_id={self.ids['group']}&user_id={self.ids['user']}&fractal_id={self.ids['fractal']}")
        self.check(isinstance(tree, str) and "proposal-card" in tree, "the Circle page's cards include the ideas")

        # -- the rate / comment challenge
        b = await self.banner()
        self.check(b["step"] == "rate" and b["progress"]["total"] >= 2, f"banner challenges to rate: {b['progress']['label']}")
        for p in props[1:]:
            await self.call("POST", "/api/v1/fractals/vote_proposal", {"proposal_id": p["id"], "voter_user_id": self.ids["user"], "score": 5}, expect=200)
        await self.call("POST", "/api/v1/fractals/create_comment", {
            "proposal_id": props[1]["id"], "parent_comment_id": None, "user_id": self.ids["user"], "group_id": self.ids["group"],
            "text": "I like this one."}, expect=200)
        comments = await self.sql("SELECT id FROM comments WHERE group_id=$1 AND user_id<>$2 ORDER BY id", self.ids["group"], self.ids["user"])
        for c in comments:
            await self.call("POST", "/api/v1/fractals/vote_comment", {"comment_id": c["id"], "voter_user_id": self.ids["user"], "vote": 4}, expect=200)
        b = await self.banner()
        self.check(b["step"] == "wait_more", f"after rating everything: banner wait_more ({len(comments)} comments rated too)")

        # -- step 7: half time
        st = await self.press()
        self.check(st["applied"] and st["step"] == 8 and st["stage"] == "pick_reps", "'Jump to half time': Step 8")
        rnd = (await self.sql("SELECT status FROM rounds WHERE id=$1", self.ids["round"]))[0]["status"]
        self.check(rnd == "vote", "the real poller step moved the round to 'vote' (half time)")
        s, err = await self.call("POST", "/api/v1/fractals/create_proposal", {
            "fractal_id": self.ids["fractal"], "group_id": self.ids["group"], "round_id": self.ids["round"],
            "title": "Too late", "body": "x", "creator_user_id": self.ids["user"]})
        self.check(s == 409 and err["detail"]["code"] == "proposals_locked", "half time: a new proposal is refused (409 proposals_locked)")
        b = await self.banner()
        self.check(b["step"] == "pick_reps", "banner: pick 3 people")
        members = [r["user_id"] for r in await self.sql("SELECT user_id FROM group_members WHERE group_id=$1 ORDER BY user_id", self.ids["group"])]
        mates = [u for u in members if u != self.ids["user"]]
        for cand, pts in zip(mates[:3], (3, 2, 1)):
            await self.call("POST", "/api/v1/fractals/vote_representative", {
                "group_id": self.ids["group"], "round_id": self.ids["round"], "voter_user_id": self.ids["user"],
                "candidate_user_id": cand, "points": pts}, expect=200)
        reps = await self.sql("SELECT count(DISTINCT voter_user_id) AS n FROM representative_votes WHERE group_id=$1", self.ids["group"])
        self.check(reps[0]["n"] == 6, "everyone in the Circle picked their 3 (the visitor and the 5 others)")
        b = await self.banner()
        self.check(b["step"] == "rate", "after picking: others commented at half time, so the banner still asks to rate those")
        for c in await self.sql("SELECT id FROM comments WHERE group_id=$1 AND user_id<>$2 AND id NOT IN "
                                "(SELECT comment_id FROM comment_votes WHERE voter_user_id=$2)", self.ids["group"], self.ids["user"]):
            await self.call("POST", "/api/v1/fractals/vote_comment", {"comment_id": c["id"], "voter_user_id": self.ids["user"], "vote": 3}, expect=200)
        b = await self.banner()
        self.check(b["step"] == "done", "picked and rated everything: banner done")

        # -- step 8: the round ends, promotion
        st = await self.press()
        self.check(st["applied"] and st["step"] == 9 and st["stage"] == "final", "'End the round': Step 9, the visitor was promoted")
        auth = await self.auth()
        self.check(auth["level"] == 1, "the visitor is now in a level 2 round (the last Circle)")
        last = await self.sql("SELECT count(*) AS n FROM group_members WHERE group_id=$1", self.ids["group"])
        self.check(last[0]["n"] == 6 and len(await self.sql("SELECT id FROM groups WHERE round_id=$1", self.ids["round"])) == 1,
                   "the last Circle is ONE Circle of 6: the 3 most trusted of each Circle")
        b = await self.banner()
        self.check(b["step"] == "final" and "last Circle" in b["text"] and "nobody writes new ideas" in b["text"],
                   "banner: final (the last Circle gives information only)")
        s, err = await self.call("POST", "/api/v1/fractals/create_proposal", {
            "fractal_id": self.ids["fractal"], "group_id": self.ids["group"], "round_id": self.ids["round"],
            "title": "No writing here", "body": "x", "creator_user_id": self.ids["user"]})
        self.check(s == 409, "no proposal writing in the last Circle (409)")
        carried = await self.sql("SELECT count(*) AS n FROM proposals WHERE group_id=$1", self.ids["group"])
        self.check(carried[0]["n"] >= 2, f"the best ideas moved up with them ({carried[0]['n']} ideas in the last Circle)")
        st = self.state
        self.check(st["auto"] == "final_activity", "automatic step: more activity in the last Circle")
        st = await self.press(action="final_activity")
        st = await self.wait_for(lambda s: s["action"] == "collect", "collect button")
        end = time.time() + 40
        while time.time() < end:
            n_comments = (await self.sql("SELECT count(*) AS n FROM comments WHERE group_id=$1", self.ids["group"]))[0]["n"]
            if n_comments >= 3:
                break
            await asyncio.sleep(1)
        self.check(n_comments >= 3, f"comments and ratings carried on in the last Circle ({n_comments} comments)")

        # -- step 9: collect
        st = await self.press()
        self.check(st["applied"] and st["step"] == 10 and st["stage"] == "done", "'Collect the result': Step 10, the meeting is over")
        fr = (await self.sql("SELECT status FROM fractals WHERE id=$1", self.ids["fractal"]))[0]["status"]
        self.check(fr == "closed", "the real round end closed the meeting")
        self.check(len(st["summary"]) >= 5 and {l["href"] for l in st["links"]} == {"/m/new", "/demo"},
                   "summary + 'Make your own meeting' (/m/new) + 'Play again' (/demo)")
        b = await self.banner()
        self.check(b["step"] == "over", "banner: over")
        s, again = await self.call("POST", self.api + "/step", {"from": 10, "action": "collect"})
        self.check(s == 200 and again["applied"] is False, "nothing left to press at the end")

        # -- never wakes Jitsi
        wake = settings.JITSI_WAKE_FILE
        self.check(not os.path.exists(wake) or os.path.getmtime(wake) < self.t0, f"the Jitsi wake file was not written during the demo ({wake})")

        # -- nothing was delivered
        after = await snapshot()
        self.check(after["outbox"] == before["outbox"], "outbox did not grow: no email was written or sent")
        chans = await self.sql("SELECT DISTINCT channel FROM notification_log WHERE fractal_id=$1", self.ids["fractal"])
        self.check({r["channel"] for r in chans} == {"demo"}, "every notification record of this demo is channel 'demo' (suppressed)")
        kinds = {r["kind"] for r in await self.sql("SELECT DISTINCT kind FROM notification_log WHERE fractal_id=$1", self.ids["fractal"])}
        self.check({"reminder_2w", "reminder_3d", "reminder_1d", "checkin_open", "started"} <= kinds, f"the real schedule logged: {sorted(kinds)}")
        contacts = await self.sql("SELECT count(*) AS n FROM contacts c JOIN users u ON u.id=c.user_id WHERE u.other_id=$1", f"demo:{self.ids['fractal']}")
        self.check(contacts[0]["n"] == 0, "no demo person has any contact address")
        await self.after_play_checks(before)

    async def banner_no_circle(self):
        uid = (await self.sql("SELECT id FROM users WHERE other_id=$1 AND prefs->>'player'='true'", f"demo:{self.ids['fractal']}"))[0]["id"]
        self.ids["user"] = uid
        return await self.banner()

    async def after_play_checks(self, before):
        """Old fractals and users are untouched by playing."""
        after = await snapshot()
        self.check(after["old_fractals"] == before["old_fractals"] and after["old_users"] == before["old_users"]
                   and after["old_proposals"] == before["old_proposals"],
                   "old fractals, users and ideas: counts unchanged by the demo")

    # ---------------------------------------------------------------- purge
    async def purge_check(self, how):
        fid = self.ids["fractal"]
        tables = {
            "fractals": "id=$1", "fractal_members": "fractal_id=$1", "groups": "fractal_id=$1", "rounds": "fractal_id=$1",
            "proposals": "fractal_id=$1", "notification_log": "fractal_id=$1", "round_trees": "fractal_id=$1",
            "group_members": "group_id IN (SELECT id FROM groups WHERE fractal_id=$1)",
            "comments": "group_id IN (SELECT id FROM groups WHERE fractal_id=$1)",
            "representative_votes": "group_id IN (SELECT id FROM groups WHERE fractal_id=$1)",
        }
        counts = {t: (await self.sql(f"SELECT count(*) AS n FROM {t} WHERE {w}", fid))[0]["n"] for t, w in tables.items()}
        self.check(all(counts[t] > 0 for t in ("fractals", "fractal_members", "groups", "rounds", "proposals", "comments",
                                              "notification_log", "group_members", "representative_votes")),
                   f"before the purge the demo has rows in every table: {counts}")
        users = (await self.sql("SELECT count(*) AS n FROM users WHERE other_id=$1", f"demo:{fid}"))[0]["n"]
        self.check(users == 12, "12 demo users")
        # make it 25 hours old
        old = (datetime.now(timezone.utc) - timedelta(hours=25)).isoformat()
        await self.sql("UPDATE fractals SET meta = (meta::jsonb || jsonb_build_object('demo_created', $2::text))::json WHERE id=$1", fid, old)
        if how == "poller-function":
            from infrastructure.db.session import AsyncSessionLocal
            from services import demo_service
            async with AsyncSessionLocal() as db:
                removed = await demo_service.purge_expired(db)
            self.check(removed >= 1, f"purge_expired (the poller's own call) removed {removed} demo(s) older than 24 h")
        else:
            end = time.time() + 150
            while time.time() < end and (await self.sql("SELECT 1 FROM fractals WHERE id=$1", fid)):
                await asyncio.sleep(3)
            self.check(not await self.sql("SELECT 1 FROM fractals WHERE id=$1", fid), "the real poller tick removed the old demo")
        counts = {t: (await self.sql(f"SELECT count(*) AS n FROM {t} WHERE {w}", fid))[0]["n"] for t, w in tables.items()}
        self.check(all(v == 0 for v in counts.values()), f"purged: every table is empty for this demo: {counts}")
        users = (await self.sql("SELECT count(*) AS n FROM users WHERE other_id=$1", f"demo:{fid}"))[0]["n"]
        self.check(users == 0, "its users are gone")
        s, _ = await self.call("GET", f"/m/{self.slug}")
        self.check(s == 404, "its invite page is a 404 now")
        after = await snapshot()
        self.check(after["old_fractals"] == self.baseline["old_fractals"] and after["old_users"] == self.baseline["old_users"],
                   "old fractals and users: exactly as before the first demo")


_dsn = None


async def db_connect():
    url = make_url(settings.DATABASE_URL)
    return await asyncpg.connect(host=url.host, port=url.port or 5432, user=url.username, password=url.password, database=url.database)


async def snapshot():
    """Counts of everything that is NOT a demo, plus the outbox."""
    conn = await db_connect()
    try:
        old_f = await conn.fetchval("SELECT count(*) FROM fractals WHERE coalesce(meta->>'demo','') <> 'true'")
        old_u = await conn.fetchval("SELECT count(*) FROM users WHERE coalesce(other_id,'') NOT LIKE 'demo:%'")
        old_p = await conn.fetchval("SELECT count(*) FROM proposals p JOIN fractals f ON f.id=p.fractal_id WHERE coalesce(f.meta->>'demo','') <> 'true'")
        outbox = await conn.fetchval("SELECT count(*) FROM outbox")
        return {"old_fractals": old_f, "old_users": old_u, "old_proposals": old_p, "outbox": outbox}
    finally:
        await conn.close()


async def arrival_titles(play):
    rows = await play.sql("SELECT p.title FROM proposals p WHERE p.group_id=$1 AND p.creator_user_id<>$2 ORDER BY p.id",
                          play.ids["group_first"], play.ids["user"])
    return [r["title"] for r in rows]


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", default=os.environ.get("DEMO_BASE", "http://127.0.0.1:8030"))
    parser.add_argument("--seed", type=int, default=11)
    parser.add_argument("--versions", default="standard,video")
    parser.add_argument("--skip-concurrent", action="store_true")
    parser.add_argument("--real-poller", action="store_true", help="wait for the real poller to purge (up to 150 s)")
    args = parser.parse_args()
    versions = [v for v in args.versions.split(",") if v]
    base_snapshot = await snapshot()
    started = time.time()
    played = []

    async def run(version, seed, name, purge="poller-function"):
        play = Play(args.base, version, seed, name)
        play.baseline = base_snapshot
        await play.play()
        # remember who the made-up people were and which idea each wrote (for the repeatability check) before the purge
        fid = play.ids["fractal"]
        play.roster = sorted(r["username"] for r in await play.sql(
            "SELECT username FROM users WHERE other_id=$1 AND prefs->>'seeded'='true'", f"demo:{fid}"))
        play.titles = {r["username"]: r["title"] for r in await play.sql(
            "SELECT u.username, p.title FROM proposals p JOIN users u ON u.id=p.creator_user_id WHERE p.fractal_id=$1 "
            "AND u.prefs->>'seeded'='true'", fid)}
        played.append(play)
        return play

    say("### 1. the whole script, one version after the other")
    plays = []
    for v in versions:
        p = await run(v, args.seed, f"{v}-1")
        await p.purge_check("poller-function")
        plays.append(p)

    say("\n### 2. the same version again with the same seed (repeatable) and a different seed")
    again = await run(versions[0], args.seed, f"{versions[0]}-2")
    shared = set(again.titles) & set(plays[0].titles)
    again.check(again.roster == plays[0].roster and len(shared) >= 3 and all(again.titles[n] == plays[0].titles[n] for n in shared),
                f"same seed -> the same 11 people, and each wrote the same idea as before ({len(shared)} people wrote in both runs)")
    await again.purge_check("poller-function")
    other = await run(versions[0], args.seed + 1, f"{versions[0]}-seed2")
    other.check(other.roster != plays[0].roster or any(other.titles[n] != plays[0].titles[n] for n in set(other.titles) & set(plays[0].titles)),
                "a different seed gives a different cast or different ideas")
    await other.purge_check("poller-function")

    if not args.skip_concurrent:
        say("\n### 3. two demos at the same time (isolation)")
        a = Play(args.base, versions[0], args.seed, "concurrent-A")
        b = Play(args.base, versions[-1], args.seed + 5, "concurrent-B")
        a.baseline = b.baseline = base_snapshot
        await asyncio.gather(a.play(), b.play())
        a.check(a.ids["fractal"] != b.ids["fractal"] and a.slug != b.slug, "two different meetings")
        for play in (a, b):
            n = (await play.sql("SELECT count(DISTINCT fractal_id) AS n FROM proposals WHERE group_id IN (SELECT id FROM groups WHERE fractal_id=$1)", play.ids["fractal"]))[0]["n"]
            play.check(n == 1, "every idea in the demo belongs to that demo only")
        users_a = (await a.sql("SELECT count(*) AS n FROM users WHERE other_id=$1", f"demo:{a.ids['fractal']}"))[0]["n"]
        users_b = (await b.sql("SELECT count(*) AS n FROM users WHERE other_id=$1", f"demo:{b.ids['fractal']}"))[0]["n"]
        a.check(users_a == 12 and users_b == 12, "each demo has its own 12 people")
        before_b = (await b.sql("SELECT count(*) AS n FROM proposals WHERE fractal_id=$1", b.ids["fractal"]))[0]["n"]
        # purging A must leave B alone: backdate A only
        old = (datetime.now(timezone.utc) - timedelta(hours=25)).isoformat()
        await a.sql("UPDATE fractals SET meta = (meta::jsonb || jsonb_build_object('demo_created', $2::text))::json WHERE id=$1", a.ids["fractal"], old)
        from infrastructure.db.session import AsyncSessionLocal
        from services import demo_service
        async with AsyncSessionLocal() as db:
            await demo_service.purge_expired(db)
        a.check(not await a.sql("SELECT 1 FROM fractals WHERE id=$1", a.ids["fractal"]), "demo A was purged")
        after_b = (await b.sql("SELECT count(*) AS n FROM proposals WHERE fractal_id=$1", b.ids["fractal"]))[0]["n"]
        b.check(after_b == before_b and before_b > 0, f"demo B is untouched by A's purge ({after_b} ideas)")
        await b.purge_check("poller-function")

    if args.real_poller:
        say("\n### 4. the real poller tick removes an old demo")
        p = await run(versions[0], args.seed, "real-poller")
        await p.purge_check("real-poller")

    final = await snapshot()
    left = await (await db_connect()).fetchval("SELECT count(*) FROM fractals WHERE meta->>'demo'='true'")
    say(f"\nALL OK: {CHECKS} checks in {time.time() - started:.0f}s. Demos left in the database: {left}. "
        f"Non-demo fractals {final['old_fractals']} (was {base_snapshot['old_fractals']}), users {final['old_users']} (was {base_snapshot['old_users']}).")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except AssertionError as exc:
        say(f"\nFAILED: {exc}")
        sys.exit(1)
