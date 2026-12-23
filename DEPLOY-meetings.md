# Deploy checklist: the meeting flow (branch `meeting-flow`)

For the owner, step by step. Every step has a check. Stop at the first check that fails and look at "Rollback" (9).
Written 2026-12-23 from what the code does now; names and paths below were checked against the code.

What goes live: invite / sign-up / check-in pages (`/m/...`), JSON API (`/api/v1/meetings`), reminders by email and
Telegram, the poller sorting only people who checked in, an opening video, optional video calls per Circle (Jitsi, on demand),
a hardened surface (headers, rate limits, stop-emails link). Old-style Fractals keep working as before.

What you need before you start: about 30 minutes, the SMTP account (7), and a second person with a phone for (8).

---

## 0. What changes for the running site (read once)

- The live container `fractal` mounts `./app` and runs `uvicorn --reload`. **Files changed in `app/` take effect at once.**
  Its environment (`ENV`, `APP_SECRET`, ...) is fixed when the container is created: a reload does not change it. So the
  new code must meet its new environment through a container **re-create** (`docker compose up -d --build`), step 4.
- On the first start the app runs `create_all` + `run_migrations` (additive: 4 new tables, new nullable columns, a public
  slug for every existing fractal). Dry run on a copy of the live database: 159 ms, nothing removed (5).
- Nothing is sent to anyone by the deploy itself (5).

## 1. Snapshot of the live database, right before

```sh
docker exec fractal_db pg_dump -U fractal_user test_fractal_db | gzip \
  | box snap fractal "before-meetings-deploy" --name db.sql.gz -
```

(`fractal_user` / `test_fractal_db` are the names in `docker-compose.yml`; if your `DATABASE_URL` names another database, use that.)

Check:

```sh
box ls snap | grep before-meetings-deploy | tail -1          # a fresh entry, today's date
gunzip -c "$(box ls snap | grep before-meetings-deploy | tail -1 | awk '{print $NF}')/db.sql.gz" 2>/dev/null | head -3
```

The second line should print the start of a dump (`-- PostgreSQL database dump`). If `box ls` prints the path in another column, take the path from the first command. An older snapshot exists
(`20261223-1248-live-db-before-meetings-deploy`) but take a new one: people may have used the app since.
Also move the stray `docker-compose.yml.bak-20261108` out of the repository (`box snap fractal "compose-bak" docker-compose.yml.bak-20261108`, then delete it).

## 2. Environment: `.env` keys and the compose file

The compose file in the branch already passes everything through (done in the worktree: see `docker-compose.yml`, block "Meetings"):
`ENV` (default `production`), `APP_SECRET`, `JITSI_DOMAIN`, `JITSI_APP_ID`, `JITSI_JWT_SECRET`, `JITSI_WAKE_FILE`
(default `/dbdata/jitsi_wanted.json`), `SMTP_HOST`, `SMTP_PORT` (default 587), `SMTP_USER`, `SMTP_PASSWORD`, `EMAIL_FROM`.

**The main checkout has an uncommitted change in `docker-compose.yml`** (`restart: unless-stopped` on the app, added 2026-11-08).
It is not in the branch. Keep it: commit it in the main checkout *before* merging (4), or the merge stops with
"local changes would be overwritten". The two changes are in different places and merge without a conflict.

Keys to add to `/srv/apps/fractal/.env` (the file stays out of git; edit it yourself, nobody else needs to see the values):

| Key | Value | Already there? |
|---|---|---|
| `APP_SECRET` | **new**, see below | no |
| `ENV` | `production` | no (the compose default is `production`, writing it makes it visible) |
| `JITSI_DOMAIN`, `JITSI_APP_ID`, `JITSI_JWT_SECRET` | from Phase 0 (`meet.ia-ai.se`, `fractal`, secret) | yes (setup.sh wrote them) |
| `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD`, `EMAIL_FROM` | from your email provider, step 7 | no. Leave `SMTP_HOST` empty to start with: mails then only go to the `outbox` table and nobody gets any |

Generate `APP_SECRET` yourself, once, on the server, and never paste it anywhere:

```sh
python3 -c "import secrets; print(secrets.token_urlsafe(48))"      # copy the line into .env as  APP_SECRET=<that line>
```

**Never change `APP_SECRET` later** while meetings are planned: every host link, personal link and verify link is signed with
it and would stop working. Back it up with the other secrets.

Check (prints no secret):

```sh
grep -c '^APP_SECRET=.\{40,\}' /srv/apps/fractal/.env          # 1
grep -c '^JITSI_JWT_SECRET=.' /srv/apps/fractal/.env           # 1
```

## 3. Image rebuild (why it is needed)

`requirements.txt` gained `greenlet>=3.0`. SQLAlchemy is not pinned and 2.1 no longer installs `greenlet` by itself, which the
async database engine needs: **an image rebuilt without it would not start**. The branch pins it, so the rebuild is safe, and
this is why step 4 uses `--build`. The image that runs now keeps working until it is rebuilt. Rebuilding also picks up
whatever new versions pip gives for the unpinned packages: that is the one real risk of the rebuild, so look at the log in step 4.

## 4. Merge and start

The branch `meeting-flow` has **uncommitted changes in the worktree**. You commit there first:

```sh
cd /srv/apps/fractal/.worktrees/meeting-flow
git status --short | head -80          # about 100 entries; no .env, no *.bak, no dump. If something odd is listed, stop.
git add -A && git commit -m "Meetings: invite, sign-up, check-in, opening, video per Circle, hardening"
cd /srv/apps/fractal
git status --short                     # the main checkout: docker-compose.yml is modified (restart line), PLAN-meetings.md, deploy/ untracked
git add docker-compose.yml && git commit -m "compose: restart unless-stopped"
docker compose stop app                # a minute of downtime beats a half-merged tree being reloaded
git merge meeting-flow
docker compose up -d --build           # re-creates the container with the new environment and the new image
```

(Skip `docker compose stop app` if you prefer no downtime: the `--reload` server then restarts once during the merge. Nothing
depends on the old behaviour; the only cost is a few seconds of errors.)

`deploy/` and `PLAN-meetings.md` are untracked in the main checkout. Commit them with the merge if you want them in git:
check first that `deploy/jitsi/.env` and `deploy/jitsi/cfg/` are ignored (`.env` is, via the repository `.gitignore`;
`cfg/` is only excluded in `.git/info/exclude`: add `cfg/` to `deploy/jitsi/.gitignore` first).

Checks:

```sh
docker ps --filter name=fractal --format '{{.Names}} {{.Status}}'          # fractal Up..., fractal_db Up...
docker logs fractal 2>&1 | grep -E "Gave [0-9]+ existing fractals a public slug|Tables created successfully|Poll worker started"
docker logs fractal 2>&1 | grep -iE "traceback|error" | head                # nothing that is new
curl -s https://fractal.ia-ai.se/health                                     # {"status":"ok",...,"env":"production"}
docker exec fractal printenv APP_SECRET | wc -c                             # a number above 40 (the length, not the value)
curl -sI https://fractal.ia-ai.se/m/new | grep -i "content-security-policy\|referrer-policy"
curl -s -o /dev/null -w '%{http_code}\n' https://fractal.ia-ai.se/app       # 200: the old web app still opens
```

Expect `Gave 21 existing fractals a public slug.` once (the number is how many fractals exist) and never again on later starts.
The old Telegram bot and `/app` keep working; open one old Fractal's tree view to see.

## 5. What happens in the first minute (from the dry run, task A)

`scripts/migration_dryrun.py` ran the new code against a restored copy of the live database (taken 2026-12-23 12:48: 21 fractals,
491 members, 250 users, old schema) inside one transaction that was rolled back. Result:

- `create_all` + `run_migrations`, twice: no error, **159 ms** the first time, 18 ms the second. No slug changed on the second run.
- Row counts of all 15 old tables unchanged. New tables `contacts`, `notification_log`, `outbox`, `help_requests`: empty.
- All **491 members are `confirmed`**; all 21 fractals have a unique, well-formed slug; none has `meta.meeting`, so none is
  treated as a new-flow meeting. New members default to `signed_up` afterwards (the old join flows set `confirmed` themselves).
- The poller (`check_fractals`, real clock, every sender replaced by a recorder) on that copy: **starts 0 fractals, closes 0 rounds,
  flips 0 rounds to voting, sends 0 messages, writes no video heartbeat file**. In the copy every fractal (21) and every round (41)
  is `closed`, so there is nothing to do. A second tick changes nothing. A positive control (a throw-away old-style fractal
  whose time had come) was started and its start messages were seen by the recorders, so "0" is a real zero.
- If the live database has an open or waiting fractal by the time you deploy, the poller treats it exactly as before, with two
  differences: the half-way message is state-based (a round past half-way that is still `open` moves to voting and sends it once,
  also after downtime, instead of only within a 5-minute window), and a late or restarted poller can no longer start a fractal twice.
  Run `docker exec -T app python scripts/migration_dryrun.py` against a newer dump (`--db <scratch copy name>`, the name must
  contain "copy") if you want the same answer for the state of that day.

## 6. The video cron job (Jitsi on demand)

Jitsi stays stopped (about 450 MB RAM when it runs, cold start about 15 s). The app writes a heartbeat file when a call is coming;
the cron job below reads it and starts or stops the stack. As devuser:

```sh
( crontab -l 2>/dev/null | grep -vF 'deploy/jitsi && ./ondemand.sh'; echo '* * * * * cd /srv/apps/fractal/deploy/jitsi && ./ondemand.sh' ) | crontab -
crontab -l | grep ondemand                       # exactly one line
```

Uninstall (and stop it now):

```sh
crontab -l | grep -vF 'deploy/jitsi && ./ondemand.sh' | crontab -
docker compose -p fractal-jitsi -f /srv/apps/fractal/deploy/jitsi/docker-compose.yml stop
```

Check: `tail -f /srv/apps/fractal/deploy/jitsi/ondemand.log` is silent until a meeting with video is within 15 minutes of its
start; `ls -l /srv/apps/fractal/data/jitsi_wanted.json` appears then. `bash scripts/test_ondemand.sh` tests the script against a fake docker.
Without the cron job, meetings with "our own video rooms" show "the call room is starting" for 90 seconds and then the host's fallback link.
Video is optional: skip this step and tell hosts to paste their own call link.

## 7. Email (SMTP): provider, DNS, test

The app sends plain SMTP (port 587 STARTTLS, or 465 TLS), nothing provider-specific. Without `SMTP_HOST` no mail leaves the server.

**Provider.** The plan does not contain a provider comparison, so these are notes from general knowledge: **check current prices and limits
on the provider's page before choosing.** Both offer SMTP and DKIM for your own domain:
- *Brevo* (smtp-relay.brevo.com, port 587, login = your account email, password = an "SMTP key" you create): free plan with a
  daily cap in the low hundreds of mails, mails carry a small Brevo footer on the free plan.
- *Resend* (smtp.resend.com, port 465 or 587, user `resend`, password = an API key): needs a verified domain, small free monthly allowance, clean mails.
A meeting of 40 people is about 40 x (1 confirmation + 3 reminders + 1 check-in + 1 started) = roughly 250 mails; a daily cap
of 100 would be too small for one meeting day, 300 is tight. A paid plan of a few euro a month removes the worry.

**Sending address.** Use a name on a subdomain, for example `EMAIL_FROM=Fractal Circle <meetings@fractal.ia-ai.se>`: it gets its
own SPF and DKIM and leaves the SPF record of `ia-ai.se` (shared with the existing mail system) alone.

**DNS** (at the DNS host for ia-ai.se; the provider's dashboard shows the exact values after you add the domain):
1. SPF: a TXT record on the sending domain: `v=spf1 include:<provider's include> ~all`. A domain may have only ONE SPF record.
   If you send from `ia-ai.se` itself instead, add the include to the existing record (today:
   `v=spf1 +a +mx +ip4:185.112.137.10 ... include:spf.wopsa.se ... ~all`) before `~all` and keep it one record.
2. DKIM: the provider gives one or more CNAME or TXT records (`<selector>._domainkey.<domain>`). Add them as shown.
3. DMARC: `_dmarc.ia-ai.se` already exists: `v=DMARC1; p=none; rua=mailto:info@ia-ai.se` (monitoring only). Keep `p=none` until
   the test below passes for a week, then consider `p=quarantine`. A subdomain inherits it.
4. Wait for the provider to say "verified" (minutes to hours).

**Settings** in `.env`: `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD`, `EMAIL_FROM`; then `docker compose up -d` (re-creates the container with them).

**Test send** (sends one mail through the app's own code; replace the address with your own):

```sh
docker exec -i fractal python - <<'EOF'
from services import notify
from services.messages import render
msg = render("cancelled", {"name": "SMTP test", "first_name": "you",
                           "stop_url": "https://fractal.ia-ai.se/m/abcd2345/stop/1.test"})
notify._deliver_smtp(notify.build_email(msg, "you@example.com"))
print("handed to the SMTP server")
EOF
```

Check: the mail arrives (Gmail: "Show original": `SPF: PASS`, `DKIM: PASS`, `DMARC: PASS`; the `List-Unsubscribe` header is there), not in spam.
Send one to a Gmail and one to an Outlook / Swedish provider address. Then create a real meeting and sign up with your own email.
**Not tested anywhere yet:** a real SMTP delivery. The code path is `services/notify.py:_deliver_smtp` (tested with a recorder only).
There is no bounce handling: a dead address is retried at each step (a failed mail does not block anything else).

## 8. First real test with two phones

Phone A = host, phone B = guest (Telegram on B is optional). Use a start time 25 minutes ahead; check-in is open then.
1. A: open `https://fractal.ia-ai.se/m/new`, make a meeting: start in 25 minutes, minimum people 2 (the form says "at least"), video off, your email as host.
   Check: the success page shows an invite link and a host link; the host mail arrives (once SMTP works).
2. B: open the invite link, sign up with an email. Check: "Check your email"; the mail arrives with a personal link and a "Stop emails" line; open the confirm link: "You're in".
3. A: also sign up on the invite page (a host is a person too). Open the host page: 2 signed up.
4. Both: open your personal link. Check: you see "Check-in is open" and the big "I'm coming" button (the window opens 60 minutes before the start). Press it on both.
5. A (host page): "Start now". Check: both phones show the Circle by themselves within about 10 seconds, with the Circle number; the "started" mail arrives.
6. Both: write one idea; open "Open my Circle"; vote; press "I'm stuck" on B: the host page lists it and the host gets a mail.
7. Telegram (optional): on B press "Open in Telegram" on another meeting's invite page; the bot answers with a personal link button.
8. Stop emails: open the footer link of any mail, press the button; make A press "Message everyone": B gets no email.
9. Video (only if step 6 of this document is done): a second meeting with "our own video rooms" in all rounds; at start press "Join your Circle's call" on both phones, allow camera and microphone. Cold start takes about 15 seconds.
10. Let it run to the end or cancel it from the host page ("Cancel": everyone gets a mail).
11. Delete the test people when done: `docker exec fractal python scripts/forget_email.py <address> --yes`.

Things to watch on the phones: the countdown, the 7-second page refresh, the time zone shown, the buttons being big enough, plain wording.
**Never tested in a real browser or on a phone** by the developer (no browser on the server).

## 9. Rollback

*Code:* the old code is the commit before the merge. In the main checkout: `git revert -m 1 <merge commit>` (or
`git reset --hard <old commit>` if nothing else was committed since), then `docker compose up -d --build`. The previous image is still on the machine as an untagged image until `docker image prune` (`docker images -a | grep fractal`), but rebuilding from the old commit is the reliable way. The old code ignores the new columns and tables.

*Database:* the new columns and tables are additive and harmless: old code ignores them (old code adding a member leaves the
default `signed_up`, which old code never reads). **Do not drop them to roll back.** Only if the data itself was damaged,
restore the snapshot of step 1 (stop the app first):

```sh
docker compose stop app
gunzip -c <path from box ls>/db.sql.gz | docker exec -i fractal_db psql -U fractal_user -d test_fractal_db
docker compose start app
```

(Restoring over an existing database gives "already exists" errors for objects that are in the dump; for a clean restore create a fresh
database first and point `DATABASE_URL` at it. Ask a root session if unsure; keep the snapshot until the next deploy.)

*Partial rollback without a revert:* switching sign-ups off is `crontab` (6) + telling hosts not to create meetings; there is no feature flag.
`APP_SECRET` empty with `ENV=production` makes every meeting link answer "not set up" (503) and leaves the old app alone.

## 10. Known gaps (decide, nothing here was retrofitted)

### Old endpoints a stranger can use against an OLD-style Fractal (and sometimes more)

New-flow meetings are protected from the old start/join/close routes and from `/test/*` and `/debug/*` (they answer 409). Old-style
Fractals have no authentication on these routes: the browser says who it is and the server believes it. All are under
`/api/v1/fractals` unless noted. Risk: **H** = a stranger can do real damage or read private data with one request, **M** = needs an id
(ids are small consecutive numbers: guessable), **L** = nuisance.

| Route | What it does | Risk |
|---|---|---|
| `GET /user/{user_id}` | returns the whole user row: name and **`telegram_id`, which for web users is the dashboard's only credential** (`web-<uuid>` / `email-<uuid>`); ids are consecutive | **H** (impersonate anyone in the dashboard) |
| `GET /get-ws-token?user_id=` | signs a websocket token for any user id | **H** |
| `POST /web_auth`, `POST /auth` | log in as the id the client sends (`web_auth`); `auth` checks Telegram init data. Anyone who knows an id is that person | **H** (with the two above) |
| `POST /create_proposal`, `/create_comment`, `/vote_proposal`, `/vote_comment`, `/vote_representative`, `/get_representatives_for_group/{id}` | act as any `user_id` in any group of any open round, old-style or meeting | **H** for ballot integrity |
| `POST /exit_fractal`, `POST /create_user`, `POST /join_fractal` | remove a person's active fractal, make users, join old-style fractals as anyone (meetings refuse) | M |
| `POST /start_fractal/{id}`, `/start_round`, `/close_round/{id}`, `/promote_to_next_round` | start, close, promote an OLD-style fractal at will (meetings refuse) | **H** for old-style |
| `POST /create_fractal`, `POST /test/create_fractal`, `POST /test/quick_start?num_users=` | create fractals (and fake users) in the live database without limit | M (database spam) |
| `POST /test/generate_proposals`, `/test/vote_all_proposals`, `/test/vote_all_comments`, `/test/generate_comments`, `/test/generate_representative_votes`, `/test/full_simulation` | fill an OLD-style fractal with fake content and votes (meetings refuse) | **H** for old-style |
| `GET /test/status/{id}`, `POST /debug/comment-votes?group_id=` | read internals (the debug route is also broken: it uses a name it never imports) | L |
| `GET /fractal/{id}`, `/{id}/tree`, `/{id}/tree_view`, `/{id}/document`, `GET /get_group_members/{id}`, `/get_proposals_comments_tree/{id}`, `/get_proposal_comments_tree/{id}`, `/get_groups_for_round/{id}`, `/rep_results/...`, `/rep_vote_card/{id}?user_id=`, `/get_next_card`, `/get_all_cards` | read any fractal's proposals, comments, names and results by number (a design choice for results; the Circle's content is public to anyone who guesses ids) | M (privacy) |
| `POST /webhook/{token}` | the Telegram webhook; the bot token is in the path, so the URL must stay secret (it is in nginx logs) | L |
| `GET /api/v1/guidance?user_id=`, `POST /api/v1/guidance/stuck` | progress counts of any user; press "I'm stuck" for any user (limited to one per person per 5 minutes, per address 60 per 10 minutes, the host mail to 6 an hour) | L |
| `GET /app?fractal_id=`, `/` | static pages | none |

Biggest single fix: sign the dashboard's identity. The personal link already identifies a person: let it mint a short-lived
session cookie and make every old route read the user from that, check membership and round state, and stop trusting `user_id`.
Until then the Circle's discussion in a meeting is only as private as the guessability of user ids; the meeting pages themselves
(sign-up, check-in, host actions, call tokens) do not depend on any of this.

### Other gaps

- Real browser, phone, SMTP and Telegram were never run (see section 8 and todo.txt).
- Rate limits are in memory, per process, reset at restart (one container: fine). They trust the LAST `X-Forwarded-For` entry only from a private
  peer; nginx's `$proxy_add_x_forwarded_for` (set in the `fractal` vhost) puts the real address last. Check again if the proxy changes.
- A host who types someone else's address gets that person ONE mail per hour (the host mail); it carries the stop link. The host's own
  address is not verified before the host link is mailed to it.
- The CSP allows inline *styles* (the templates have `style=""` attributes); scripts are `'self'` only. `/m/new`, personal and host pages may
  be framed by `web.telegram.org` / `*.telegram.org` (Telegram Web shows Mini Apps in a frame); every other page may not be framed.
- No bounce handling, no email-per-day cap, no admin page for people's data (use `scripts/forget_email.py`).
- The hosts see attendees' email addresses and names on the host page (by design). The `outbox` table keeps full mail bodies (with personal links)
  when `SMTP_HOST` is empty; with SMTP set nothing is stored.
- `PLAN-meetings.md` and `deploy/` are untracked in the main checkout until you commit them.

---

## 11. Demo (try the whole meeting in five minutes, nothing is sent)

**What it is.** A visitor opens `/demo`, picks "Standard" or "With video call", and plays a whole meeting alone: sign up with a
name, skip ahead two weeks, check in, write one idea, see ideas arrive from 11 made-up people (a lighthouse theme, warm and
silly, in English), rate, jump to half time, pick 3 people, get promoted to the last Circle, collect the result. A floating bar
("Step N of 10", one big button) guides it. The made-up people act through the SAME service functions real users use. The meeting
is a real meeting row (`meta.demo = true`), so the real schedule, Circles, half time and scoring run for it.

**URLs.** `/demo` (start page), `POST /demo/start` (the same button without JavaScript), `/m/<slug>` (invite, name only),
`/m/<slug>/me/<token>` (personal page), `/app?fractal_id=<id>&demo=1` (the Circle page with the bar),
`/api/v1/demo/...` (start, signup, state, step), `/demo/<slug>/call/<token>` (the simulated call of the video version).
The script that plays it over HTTP: `scripts/simulate_demo.py` (dev stack only).

**Video version.** The call is SIMULATED. The demo meeting has no Jitsi provider, no JWT and never writes the wake file
(`video_wake` skips demo meetings). The "Join your Circle's call" button opens `templates/demo_call.html`: a Jitsi-looking grid of silent, moving puppet tiles (see
"The puppet" below), labelled "Demo call, simulated". No microphone or camera is asked for and nothing makes a sound.

**Nothing is sent.** `services/notify.py` checks `meta.demo` first: no adapter (Telegram, email, web) is asked, the outbox is not
written, SMTP is never called. Only a record with channel `demo` goes into `notification_log` ("this would have been sent"). Demo
people have no contact addresses and `demo-` Telegram ids; the email sign-up routes refuse a demo with 409. Checked with SMTP
configured (`tests/test_demo_guards.py`) and in `scripts/simulate_demo.py` (outbox unchanged, every record channel `demo`).

**Limits.** At most 30 demos alive at once (the start page then says it is busy, HTTP 503); 5 starts per IP per hour
(`DEMO_START_PER_HOUR` in the environment changes it; the in-memory counters reset when the app restarts).

**Purge.** The poller removes every demo 24 hours after it was made (step 3 of the poller tick, `demo_service.purge_expired`),
with its made-up people, the visitor, Circles, rounds, ideas, comments, votes and notification records. Old fractals and real
meetings are never touched. Demos never appear in the old fractal lists or counts.

**See demos in the live database (read-only):**

```sh
docker exec fractal_db psql -U fractal_user test_fractal_db -c \
  "select count(*) as demos from fractals where meta->>'demo' = 'true'; select count(*) as demo_users from users where other_id like 'demo:%';"
```

**Remove ALL demo data now** (also safe to run twice; it only deletes meetings flagged `demo` and users `demo:<id>`):

```sh
docker exec fractal python - <<'PY'
import asyncio
from sqlalchemy import select
from infrastructure.db.session import AsyncSessionLocal
from infrastructure.models import Fractal
from services import demo_service
async def main():
    async with AsyncSessionLocal() as db:
        ids = [f.id for f in (await db.execute(select(Fractal))).scalars().all() if (f.meta or {}).get("demo")]
        for i in ids:
            await demo_service.purge_demo(db, i)
        print("removed demos:", len(ids))
asyncio.run(main())
PY
```

To switch the demo off without deleting code: remove the `/demo` router lines in `app/main.py`; the poller's purge step then still
cleans up old demos until none are left.

### The puppet (opening and call screen)

**What uses it.** Both versions: the opening after "Start the meeting" (`window.FMDemo.renderOpening` in `static/demo_director.js`:
the puppet speaks a narration, its mouth follows the loudness of the voice through an AnalyserNode, mood gestures at fitting
words, timed captions underneath, a Skip button; `demo_service._opening()` sends the data). Video version only: the call screen
(`templates/demo_call.html`, `static/demo_call.js`, `static/demo_call.css`; data `demo_service.call_info()`), where several
puppets share one loop on one clock, with NO sound; the plan is plain data in `static/demo/choreography.json` (who talks, who
reacts, who laughs, when; edit freely, the file explains itself).

**Files (all committed; sizes of the 2026-12-23 export).**

| Path | What | Size |
|---|---|---|
| `app/static/puppet/avatar.js` | the real-time player of the `speak` project (`SpeakAvatar.load`, `avatar.draw(ctx, level, ms, mood, round)`) | 17 KB |
| `app/static/puppet/puppet/` | the pack: 57 small WebP pictures + `avatar.web.json` (mouths, eyes, smiles, hands, poses) | 1.6 MB |
| `app/static/demo/opening.mp3` | the narration, one English voice, mono 24 kHz 48 kbit/s, about 40 s | 237 KB |
| `app/static/demo/opening.json` | timed captions and the puppet's moods for the narration | 2 KB |
| `app/static/demo/choreography.json` | the call's loop (24 s, 6 seats) | 3 KB |

**Regenerate the pack** (needs the `speak` project at `/srv/apps/speak`; it only reads from it and writes here):

```sh
cd /srv/apps/speak && ./export_web.py puppet --into /srv/apps/fractal/<worktree>/app/static/puppet
```

This writes `puppet/avatar.js` and the pack in `puppet/puppet/`. After a new export, look at the call screen once: the call
copies the player's moving parts so that all tiles share one set of pictures (`another()` in `static/demo_call.js`); if the player's
fields change, it falls back to one copy of the pictures per tile (works, but uses more memory).

**Regenerate the narration** (once, by hand; not at run time): `scripts/make_demo_narration.py` (its header has the exact
steps: download the Piper voice model, then run it). Edit the words, captions and gestures in `LINES` there. It rewrites
`opening.mp3` and `opening.json`. Voice: Piper (MIT licence, free, runs on this machine, no account, no cost per use) with the
public English voice `en_US-ljspeech-high`, trained on the LJ Speech recordings, which are in the PUBLIC DOMAIN (so the audio
may be used and shared freely). The model files (63-114 MB) are not in the repo. Kokoro (the talk project's TTS) was not
running and other projects' services are not started for this; espeak-ng is not installed; Piper sounded the most natural
that was available here.

**Caching.** `services/httpguard.py` sends `Cache-Control` for these files: URLs asked for with `?v=<mtime>` (the page adds it:
player, narration, choreography, demo scripts and styles) are kept for a year; the pack's pictures are kept for a week (the
player builds their URLs, so they carry no version: after a new export they can be stale for a visitor for up to a week).
A missing file is a plain 404 and is never cached.

**Security.** `media-src 'self'` is added to the Content-Security-Policy of demo pages only (the voice file); `script-src` stays
`'self'`, no `blob:`. Names and captions are only ever set with `textContent`; the templates escape names.

**If something does not play.** No sound (autoplay blocked, a muted phone, a failed download, "reduce motion"): the opening
shows the captions on a timer, the puppet "talks" without a voice, and a "Tap to hear the welcome" button appears when sound
was blocked. Skip always works. The opening can never block the visitor from continuing.

**Checked here and not checked.** Everything above ran in headless Chromium on the dev stack (voice decoded and played on the
audio clock, captions, gestures, tiles, hand, layouts at 390 px and 1100 px, reduced motion, blocked sound). Real phones (iPhone
silent switch, Android Chrome autoplay, low-end CPU) were not tried: do that once before showing the demo to people.
