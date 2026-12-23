# Plan: easy meetings — invite, sign up, remind, check in, sort, (video)

Written 2026-12-23. Status of each phase is in the table at the bottom; the orchestrator (the Claude
session that wrote this) updates it. Phase agents must NOT edit this file.

## Goal

A host sets up a meeting in one minute and shares one link. People sign up with an email (or
Telegram), get reminders, check in during the last hour, and when the meeting starts the people who
checked in are sorted into Circles. Optional: a video call per Circle (self-hosted Jitsi), and an
opening video or live stream. Users are often not tech-savvy: every screen says what to do next.

## Assumptions (decided, do not re-ask)

- **Check-in:** opens at T-60 min, closes at start + 5 min grace. Only checked-in people are sorted.
- **"First x meetings" for video:** the first x *rounds*. Setting `video.rounds` = `"all"` or an int N.
- **Jitsi:** self-hosted on this machine at `meet.ia-ai.se`, JWT auth (our server signs tokens, nobody
  logs in, strangers cannot create rooms). One room per Circle, named by the app. No breakout-room API.
- **Opening video / live stream:** the host pastes a YouTube/Vimeo URL; it is embedded, not a Jitsi
  call (Jitsi does not scale to big plenaries).
- **Email:** plain SMTP via env (`SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD`, `EMAIL_FROM`),
  so the provider is a config choice. No SMTP configured = emails go to an `outbox` table only
  (dev/test mode). No new Python dependencies unless unavoidable (the Docker image is rebuilt on deploy).
- **Times:** stored UTC. Browser sends ISO-8601 with offset. Pages render in the viewer's timezone.
- **Round length** is in minutes in `meta.round_time` (existing). The host picks presets
  (30 min / 1 day / 3 days / custom); remove the 120-minute cap.
- Out of scope (later): keeper role / recurring series (see `todo.txt`), synthesis phase, WhatsApp/Discord
  adapters (but the `notify()` design must make adding one a single new adapter), retrofitting auth on
  all old endpoints (see Security).

## Facts about the existing code (verified by reading, 2026-12-23)

- Live site: container `fractal` mounts `./app` with `uvicorn --reload`, DB is the live Postgres.
  **Editing /srv/apps/fractal/app changes production immediately. Never do it.** Work only in the
  git worktree `/srv/apps/fractal/.worktrees/meeting-flow` (branch `meeting-flow`).
- `services/fractal_service.py:check_fractals` (poller, 60 s) starts `waiting` fractals when
  `start_date <= now`, closes rounds, and fires "halfway" only inside a 5-minute window (misses it if
  the server was down). `start_fractal` sorts ALL `FractalMember` rows with `left_at IS NULL`.
- Sorting: `domain/fractal_logic.py:divide_into_groups` (random, even sizes) via `start_round`.
- Web create form (`templates/dashboard.html`, `web-create-btn`) sends no `start_date`, so the
  fractal starts within a minute with one member. Telegram create is a text FSM (`CreateFractal.*`
  in `telegram/handlers/fractal_telegram.py`) plus a broken `/create_fractal` command
  (`parse_start_date` called with wrong arguments).
- Identity: `User.telegram_id` holds a Telegram numeric id OR a browser id `web-<uuid>`. The helpers
  `send_message_to_members` / `send_message_to_web_app_members` do `int(user.telegram_id)` and skip
  on ValueError, so **web guests never get Telegram or websocket pushes**. Test users have numeric
  ids 20000-299999 and are deliberately skipped by senders. Keep that.
- Config is in `meta` (JSON) on `Fractal`; `settings` column is legacy. Schema changes: add models and
  append idempotent `ALTER TABLE ... IF NOT EXISTS` statements to `MIGRATIONS` in `main.py`.
- `main.py` lifespan: if `poller_started` is already set, `poll_task` is undefined in `finally` (NameError).
- Almost no endpoint is authenticated; routes take `user_id` from the client. Known (`todo.txt`).

## Conventions for every phase

- Work in the worktree. Dev stack: `docker compose -f docker-compose.dev.yml -p fractal-dev up -d --build`
  (Phase 1 creates it: separate DB, port 127.0.0.1:8031, dummy `BOT_TOKEN=000000:dev`).
  **Never read or copy `/srv/apps/fractal/.env`, never use the real bot token, never touch the
  `fractal` / `fractal_db` containers.** Do not restart or modify other containers.
- **Do not commit, push or merge.** Leave changes in the worktree. The user merges `meeting-flow`.
- Time must be injectable: functions that depend on "now" take `now: datetime | None = None`.
- Tests: pytest in the dev container (`docker compose -f docker-compose.dev.yml -p fractal-dev exec app
  python -m pytest -o anyio_backend=asyncio -q`). Existing tests must still pass (compare to a
  baseline run before changes; report pre-existing failures instead of "fixing" unrelated ones).
  Every phase adds tests for what it adds.
- Mako templates auto-escape `${}` (filter `h`); user text must stay escaped. Use `| n` only for known-safe values.
- Don't print or log tokens, secrets or emails of real users. Pages must work on a phone, big tap
  targets, plain words, no jargon ("Circle" is fine; "Gold/Silver/Bronze" is explained).
- End of phase: report (a) what was built, files touched, (b) tests run with results, (c) anything
  not done or decided differently, (d) what the next phase must know.

## Tokens and identity (used by phases 1-5)

- `APP_SECRET` (new setting, env). Dev compose sets a fixed value; prod needs one in `.env` at deploy.
- Host link: `/m/<slug>/host/<token>`, `token = hmac(APP_SECRET, "host:"+fractal_id)` (url-safe, 22+ chars).
- Attendee personal link: `/m/<slug>/me/<token>`, `token = hmac(APP_SECRET, "member:"+fractal_member_id)`.
  It identifies the person without a password and is in every email and Telegram message.
  Compare with `hmac.compare_digest`.
- `Fractal.slug`: 8 random url-safe chars, unique, the public id in invite links. Numeric ids stay
  internal. Old `?fractal_id=` links keep working.
- Email signup creates a `User` (`telegram_id = "email-<uuid>"`) + `Contact(kind="email", verified_at=None)`.
  Verified when the person clicks the link in the confirmation email (double opt-in); reminders only
  go to verified emails. A person who signs up from Telegram gets a `Contact(kind="telegram")`.
  The same person may later add an email on their personal page.

---

## Phase 0 — Jitsi infrastructure (main checkout, `deploy/jitsi/`, no app code)

Self-hosted Jitsi that only our server can open rooms on.

Build in `/srv/apps/fractal/deploy/jitsi/` (new, untracked is fine; not mounted by the live container):
- `docker-compose.yml` using the official images (`jitsi/web`, `jitsi/prosody`, `jitsi/jicofo`,
  `jitsi/jvb`, tag `stable`; check the current official docker-jitsi-meet `docker-compose.yml` and
  `env.example` and follow them). JWT auth (`AUTH_TYPE=jwt`, `ENABLE_GUESTS=0`, app id `fractal`,
  `JWT_APP_SECRET` from env, accepted issuer/audience `fractal`), `PUBLIC_URL=https://meet.ia-ai.se`,
  web bound to `127.0.0.1:8000` only (nginx fronts it, no Jitsi TLS), JVB UDP 10000 published,
  `JVB_ADVERTISE_IPS=65.21.244.96`, lobby/recording/etherpad/transcription off, prejoin page off if
  JWT allows it, resource-limited (`mem_limit`) because the machine has ~7 GB RAM and 11 GB disk.
- `setup.sh` (idempotent, run as devuser): creates `deploy/jitsi/.env` (mode 600, gitignored) with
  generated passwords + `JWT_APP_SECRET`, creates config dirs under `deploy/jitsi/cfg/`, and, only if
  absent, appends `JITSI_DOMAIN=meet.ia-ai.se`, `JITSI_APP_ID=fractal`, `JITSI_JWT_SECRET=<same
  secret>` to `/srv/apps/fractal/.env` WITHOUT printing it. Never prints secrets.
- `nginx-meet.conf`: vhost for `meet.ia-ai.se` (80->443, certbot paths like the `fractal` vhost,
  proxy to 127.0.0.1:8000, websocket upgrade for `/xmpp-websocket` and `/colibri-ws/`).
- `README.md`: what runs, how to start/stop/update, the RAM/disk cost, how the app signs tokens
  (claims: `iss`/`aud`/`sub`=`meet.ia-ai.se`/`room`, `context.user.name`, `exp`), and how to test.
- Verify locally without root: bring the stack up bound to localhost, check containers healthy,
  `curl -s localhost:8000` serves the web app, prosody logs show JWT auth active, a token-less
  websocket connect to `/xmpp-websocket` is refused or gets no room, and a stdlib-HS256 token for a
  room is accepted by the XMPP auth (if testable without a browser; otherwise say what could not be
  tested). Then `docker compose down` (leave it stopped; do not leave containers running).
  Watch `free -m` and `df -h /`; stop if free RAM < 1 GB.
- Update `/srv/apps/fractal/root.md`: Task 1 (already drafted by the orchestrator) must be correct:
  exact commands, each safe to run twice, checks, and the DNS prerequisite for the user
  (A record `meet.ia-ai.se -> 65.21.244.96`; certbot needs it first). Heading format is fixed:
  `## Task N — <what> [ ]`.

Done when: stack boots locally, checks above reported honestly, `root.md` Task 1 is accurate,
`deploy/jitsi/.env` and `cfg/` are gitignored, nothing left running.

## Phase 1 — Core backend (worktree)

1. `docker-compose.dev.yml` (+ baseline test run before any change).
2. Models + MIGRATIONS: `Fractal.slug` (unique, backfilled for existing rows), `Fractal.host_user_id`
   (nullable); `FractalMember.status` (`signed_up` default | `confirmed` | `declined` | `no_show`),
   `confirmed_at`; `contacts` (user_id, kind, address, verified_at, created_at; unique user_id+kind+address);
   `notification_log` (fractal_id, user_id, kind, channel, sent_at; **unique** fractal_id+user_id+kind+channel);
   `outbox` (to_address, subject, body_text, body_html, created_at, sent_at, error).
   Existing members become `confirmed` in the migration (so running fractals are unaffected).
3. `services/notify.py`: `notify(db, user_ids, event, ctx)` resolves each person's channels and sends
   through adapters: `telegram` (existing senders), `email` (SMTP via `asyncio.to_thread(smtplib)`, or
   `outbox` when SMTP unset), `web` (existing websocket push). One adapter interface
   (`async send(user, message) -> bool`) so a new chat app is one new class. Idempotent through
   `notification_log`. Keep skipping numeric test ids 20000-299999.
   Message content lives in `services/messages.py` as plain templates (subject, text, html) for events:
   `signup_confirm`, `reminder_2w`, `reminder_3d`, `reminder_1d`, `checkin_open` (1 hour), `started`
   (with the person's circle), `postponed`, `cancelled`, `host_created`. English now; strings in one
   place so a translation is easy later. Every email has the personal link, the local-time-agnostic
   start (UTC + a link to the invite page that shows local time) and an `.ics` link.
4. Meeting service (`services/meeting_service.py`): create (name, description, start_at, round_time,
   group_size, reminders default `[20160, 4320, 1440, 60]` minutes, `min_participants` default 4,
   `checkin_minutes` 60, `video`, `opening` placeholders in `meta`), tokens, signup (email or existing
   user), verify email, check-in (`confirm`/`decline`, only inside the window), `ics_for(fractal)`.
5. Poller (`check_fractals` refactor, `now` injectable):
   - reminders: for each `waiting` fractal and each verified member/contact, send offset k if
     `now >= start - k`, not logged, and no later offset already due (a person who signed up 2 days
     before gets only the 1d and 1h ones, plus the signup confirmation). Offsets already in the past
     at signup time are never sent.
   - at T-checkin: status `waiting -> checkin` (new status), send `checkin_open` to all signed-up.
   - at start: if confirmed < `min_participants` -> status `postponed` (the poller ignores it), notify the
     confirmed people and the host; the host sets a new start on the host page, which sets `waiting`
     again and re-sends the schedule. Otherwise mark non-confirmed members `no_show`, call
     `start_fractal` with confirmed members only, send `started`. Late check-in is allowed until
     start + 5 min, then the window closes.
   - halfway becomes state-based (`now >= half_way and status == open`), not a 5-minute window.
   - fix the `poll_task` NameError in `main.py` lifespan.
   - all of it idempotent (poller restarts, `--reload`).
6. API (JSON, under `/api/v1/meetings`): `POST /` create -> returns slug, invite url, host url;
   `GET /{slug}` public info (no secrets); `POST /{slug}/signup` {email | telegram link}; `GET /verify/{token}`;
   `GET /{slug}/me/{token}` state for a person (their status, check-in open?, circle once started);
   `POST /{slug}/me/{token}/confirm|decline`; `GET /{slug}/host/{token}` counts + list (names, status,
   no emails shown except to host), `POST .../host/{token}/start|postpone|cancel|message`;
   `GET /{slug}/event.ics`. Rate-limit signup per IP (simple in-memory is fine).
7. Tests with a fake clock: signup timing cases (14 d, 3 d, 1 d, 40 min before), check-in window edges,
   only confirmed sorted, min-participants path, reminder idempotency (run poller twice), halfway after
   downtime, ics output parses, tokens reject tampering, test-user skipping.

Done when: all of the above passes in the dev stack; old endpoints and tests unchanged in behaviour.

## Phase 2 — Web UI (worktree)

Pages as Mako templates, no front-end build. Mobile first, large buttons, one primary action per screen.
- `GET /m/new` host form: name, description, start (`datetime-local`, browser tz), round length presets,
  circle size, reminders (checkboxes for 2 weeks / 3 days / 1 day / 1 hour, all on), video on/off
  (+ rounds), opening video URL (optional), host email (optional, to get the host link by mail).
  Shows projected number of rounds and end ("40 people -> 3 rounds -> ends about ...", from the
  existing grouping/promotion logic with an assumed head count slider).
  After create: success page with the invite link, copy button, share buttons (Telegram, WhatsApp,
  email), "add to my calendar", and the host link ("bookmark this").
- `GET /m/<slug>` public invite page: name, description, start in the viewer's timezone + countdown,
  "Add to calendar", signup box (email, optional name), "or open in Telegram" button
  (`t.me/<bot>?start=fractal_<id>`). After signup: "Check your email" + what happens next in 4 lines.
- `GET /m/<slug>/me/<token>` personal page: status, the next thing to do. During the check-in
  window one huge "I'm coming" button (and a small "I can't make it"). After confirming: waiting
  room placeholder ("starts in mm:ss", polls `/state` every 5-10 s; no websocket dependency).
- `GET /m/<slug>/host/<token>`: signed up / confirmed counts, list, buttons Start now (confirmation
  dialog), Postpone (new time), Cancel, Message everyone; shows reminder schedule with sent/pending.
- Telegram: replace the text FSM with a single button that opens the web form (`WebAppInfo`
  `/m/new`) and make the bot's share text/links use `/m/<slug>`; keep `?start=fractal_<id|slug>`
  deep link working for signup (creates a `Contact(kind="telegram")` and a member). Delete the broken
  `/create_fractal` command. Reminders to Telegram users include the personal link as a web_app button.
- Dashboard web create form: replace by a link to `/m/new` (the `/app` entry keeps working for joining).
- Landing page: the "Start a Fractal" button goes to `/m/new`.
- Tests: route tests for each page (status codes, escaping of a hostile name, token checks), plus a
  scripted flow in `scripts/simulate_meeting.py`: create -> 12 signups -> advance fake time through
  all reminders -> check-in 10 -> start -> assert groups contain only the 10.

Extra requirements found after Phase 1 (do these too):
- **Auto-verify**: opening the personal link for the first time marks that person's email contact
  verified (they proved they own the inbox). Add it in the service layer with a test.
- `verify_url()` must point at a web page (`/m/<slug>/verify/<token>` -> shows "You're in" and links to the
  personal page), not at the JSON API. The JSON endpoint stays.
- The Telegram deep link `?start=fractal_<id|slug>` currently goes through the old `join_fractal` and
  would skip check-in for new-flow meetings: route new-flow meetings through
  `meeting_service.signup_telegram(...)`; old-style fractals keep the old path.
- The existing dashboard identifies a user by `localStorage.fractal_web_id` (= `User.telegram_id`, for
  email users `email-<uuid>`). The personal page must set it (from `member_view().dashboard.web_id`)
  before linking into `/app?fractal_id=...`, so "Open my Circle" opens the dashboard as that person.
- Run the tests with `--continue-on-collection-errors`.

Done when: a person with a phone can go invite -> signup -> check-in using only the pages, verified by
the scripted flow, and screenshots/HTML of each page were reviewed for plain language.

## Phase 3 — Guided experience, waiting room, opening video (worktree)

- Status `opening`: when `meta.opening.url` is set, at start time everybody who checked in sees the
  opening (YouTube/Vimeo embed; parse watch/live/short URLs into embed URLs; allow-list hosts) for
  `meta.opening.minutes`; Circles form when it ends (or the host presses "Start circles now").
  Pre-recorded: embed with `start=` offset = seconds since start so latecomers join mid-video.
  Live: plain embed. Host page gets "Start circles now".
- Waiting room (confirmed, before start): countdown, "how this works" in 4 steps, a 2-minute
  practice link to the existing demo tree, a test-your-sound hint only if video is on.
- Guided banner in the dashboard (Telegram Mini App and web): derived from round/group/user state
  already available (round status open/vote/closed, proposals made, comments/votes remaining):
  one sentence + one button + time left. States: introduce yourself / write one idea (one sentence is
  enough) / read and rate (progress "4 of 7") / pick 3 people who speak for you (rename Gold/Silver/
  Bronze to "1st choice / 2nd / 3rd" in the UI) / you're done, wait for the next round / you were
  chosen to go on / the meeting is over, see the result.
- Replace the "you HAVE to vote on EVERY proposal" wording with progress and what happens if you skip.
- "I'm stuck" button: sends the host (later: keeper) a message with the person's circle.
- Started message for each person: their Circle, the other first names, the deadline.
- **First item, before anything else: close the old-endpoint bypass for new-flow meetings.** For fractals
  with `meta["meeting"]`, the old unauthenticated endpoints must not let a stranger change the meeting:
  `join_fractal` (used by `/web_auth?fractal_id=`, `/join_fractal`, the bot's `/join`) must refuse and
  say "sign up on the invite page /m/<slug>" (friendly message in `/web_auth`'s error path and the bot);
  `/start_fractal/{id}`, `/start_round`, `/close_round/{id}`, `/promote_to_next_round` must refuse
  new-flow meetings (host and poller use the service layer, not these routes). Old-style fractals keep
  working unchanged. Existing members of a new-flow meeting who are already in a Circle must still be
  able to use `/web_auth` normally (it is how "Open my Circle" works). Add tests for each refusal and
  for the allowed path.
- Do not rewrite `dashboard.html` wholesale; add the banner as a self-contained block.
- Tests: state-to-banner function unit-tested for every state; opening URL parsing (incl. hostile URLs).

## Phase 4 — Video per Circle (worktree)

- `services/video.py`: provider interface `room_for(fractal, round, group, user) -> {url, jwt?}`.
  Providers: `jitsi` (self-hosted, JWT HS256 from `JITSI_JWT_SECRET`, claims per `deploy/jitsi/README.md`,
  `exp` = round end + 15 min, user name = first name, moderator false), `link` (host-pasted URL,
  one shared link, no per-Circle rooms), `none`. Room name `f<fractal>-r<level>-c<group>-<hmac8>`
  (not guessable, deterministic so everyone in a Circle lands in the same room).
- Settings from the host form: `video.provider`, `video.rounds` (`"all"` or N = first N rounds),
  `video.link`. If Jitsi env is not configured, the host form hides/disables the Jitsi option and the
  fallback is `link` or none; nothing crashes.
- UI: a "Join your Circle's call" button in the guided banner and personal page when video applies to
  this round; opens the Jitsi external API embed in the page (`https://meet.ia-ai.se/external_api.js`) with
  mic/camera prompt help text ("Your browser will ask to use the camera. Press Allow."), and a
  "can't join? open in a new tab" link. Text chat stays in the app; video complements the Circle.
- Round results are not affected by who joined the call.
- Tests: token claims and expiry, room name determinism and per-circle uniqueness, provider fallback,
  `video.rounds` boundaries. An end-to-end join cannot be tested without a browser; say so.
- **On-demand Jitsi (owner decision 2026-12-23; root.md Task 1 result).** The stack is stopped by default
  (~450 MB RAM when running; cold start ~15 s; while stopped `https://meet.ia-ai.se` answers 502). The app
  runs in a container and must NOT get the Docker socket. Design, build all of it:
  * App side `services/video_wake.py`: a *heartbeat file* `JITSI_WAKE_FILE` (setting, default
    `/dbdata/jitsi_wanted.json`; `/dbdata` is the `./data` mount, shared with the host), written atomically
    (`tmp` + `os.replace`) as `{"until": <iso utc>, "reason": "...", "written": <iso>}`. The poller
    (`run_schedule`, injectable `now`) refreshes it every tick with `until = now + 20 min` while ANY
    new-flow meeting with video enabled is (a) in `checkin` or `opening`, within 15 min before its start,
    or (b) running with a video round open or whose round ended less than 15 min ago. No such meeting =
    do not touch the file (the host script lets it expire). Never raise if the file cannot be written
    (log once, video falls back to the link/none behaviour).
  * Host side `deploy/jitsi/ondemand.sh` (bash, idempotent, `flock` so two runs never overlap; devuser's
    cron runs it every minute): reads the file; if `until` is in the future and the stack is not running ->
    `docker compose -p fractal-jitsi start`; if missing/expired and running -> `stop`; a file older than
    1 h or unparsable counts as expired; logs one line per action to `deploy/jitsi/ondemand.log` (rotate
    simply: truncate above 200 KB). Use `python3 -I` or jq-free parsing; no new tools. Test it against a
    fake `docker` stub in a temp dir (start/stop/no-op/expired/garbage/lock cases) and, once, for real
    with the stack: write a file with `until` = now+3 min, run the script, expect up in ~15-30 s and
    `python3 -I deploy/jitsi/check-jwt.py` passing; remove the file's validity, run the script after the
    expiry, expect the stack stopped. Leave the stack STOPPED at the end. Do NOT edit any crontab: write the
    exact crontab line and the install/uninstall commands into `deploy/jitsi/README.md` and the Phase 5 deploy
    checklist (the owner installs it).
  * Readiness: `video.ready()` does a server-side `GET https://<JITSI_DOMAIN>/` with a 3 s timeout, cached
    5 s, ready on 200 (and the websocket path is not needed). While not ready the join widget shows
    "The call room is starting, one moment..." and retries every 3 s; after 90 s it shows the fallback
    message and the host-pasted `video.link` if any. Never block page rendering on it.
  * The checks for who needs a call are pure functions (`wake_needed(meetings, now)`) with table tests.
- If `deploy/jitsi` is up (it is not by default) a smoke test against the real server is welcome; the
  on-demand script test above covers it.

## Phase 5 — Integration, hardening, docs (worktree)

- Full scripted run through all phases with the fake clock (12 and 40 fake people; 40 gives 3 rounds).
- Security pass limited to the new surface: token checks everywhere, host-only actions, escaping, signup
  abuse (rate limit, email header injection, open redirects), `.ics` injection, embed URL allow-list,
  nothing secret in logs. List the old unauthenticated endpoints a stranger could still use against a
  meeting (start/close/vote as someone else) so the user can decide; do not retrofit them.
- Update `README.md` (setup, env vars, `APP_SECRET`, SMTP, Jitsi), `documention` (user manual: invite,
  signup, check-in, circle call), `todo.txt` (what remains: keeper/series, old endpoint auth,
  translations, WhatsApp adapter).
- Deploy checklist file `DEPLOY-meetings.md`: env to add to the live `.env`, `box snap` of the DB
  before the first start with the new code (MIGRATIONS are additive but run on start), merge steps,
  rollback, root.md tasks that must be done first (Jitsi, SMTP DNS: SPF/DKIM for the sending domain).
- Final report: diff stat, test results, known gaps.

---

## Notes from finished phases

- Phase 0: JWT claims for Phase 4 are in `deploy/jitsi/README.md` and `deploy/jitsi/check-jwt.py`
  (`make_token()` is the reference): HS256, `iss`=`aud`=`fractal`, `sub`=`meet.ia-ai.se`, `room` = exact
  lowercase room name (never `*`), `exp` = round end + 15 min, `context.user.name`, no moderator claim.
  Embed: `new JitsiMeetExternalAPI("meet.ia-ai.se", {roomName, jwt, parentNode})`.
  `JITSI_DOMAIN`, `JITSI_APP_ID`, `JITSI_JWT_SECRET` are already in `/srv/apps/fractal/.env`, but the live
  container does not read that file: its env comes only from the `environment:` list in
  `docker-compose.yml`. **Deploy must add `APP_SECRET`, `JITSI_*`, `SMTP_*`, `EMAIL_FROM` there**
  (Phase 5 checklist). Not tested: real browser join, UDP 10000 from outside, TURN (none; UDP-blocked
  networks get no media). Disk: 8.8 GB free (88% used) after the images.

- Phase 1 (read its code in the worktree; API shapes are in the docstring of `routers/meetings_router.py`
  and the function list is in `services/meeting_service.py`): new-flow meetings are those created by
  `meeting_service.create_meeting` (`meta["meeting"]=True`); old-style fractals behave as before.
  Test command that works: `docker compose -f docker-compose.dev.yml -p fractal-dev exec -T app python -m
  pytest -o anyio_backend=asyncio -q --continue-on-collection-errors` (old `tests/test_simulate.py` has a
  collection error from before, ignore it). `requirements.txt` got `greenlet>=3.0`: unpinned SQLAlchemy
  2.1 no longer installs it, so **rebuilding the live image without it breaks the app** (existing image
  is fine until rebuilt). Deploy needs `ENV=production` AND `APP_SECRET` in compose (default ENV is
  `development`, which silently uses a random per-process secret and breaks links at each restart).
  Rate limiter trusts the last `X-Forwarded-For` only from private peers: check at deploy.
  Unverified emails only get signup_confirm/host_created/postponed_host; others need verification.
  Before the first prod start with the new code: restore a `pg_dump` of the live DB into a scratch dev
  DB and start the new code on it (migration dry run).

- Phase 2: pages router `routers/meeting_pages.py` (`/m/new`, `/m/<slug>`, `/m/<slug>/me/<token>`,
  `/m/<slug>/host/<token>`, `/m/<slug>/verify/<token>`), templates `meeting_*.html`, static `meetings.css`,
  `meetings.js` + one JS per page. The personal page's screen comes from `member_view()["ui_state"]`
  (`UI_STATES`: cancelled, postponed, over, started, starting, checkin, waiting, declined, no_show,
  before) rendered inside `<div id="live" data-sig data-state>`, polled every 7 s; whole `#live` is replaced
  on each change (hook the `fm:live-updated` event or delegate at document level). Empty placeholder
  slots: `#waiting-howto`, `#waiting-practice` (waiting) and `#video-slot` (started). Host actions are
  `data-host="..."` buttons in `meeting_host.html` / `meeting_host.js`. Template helpers `utc_full`,
  `utc_short`, `utc_hm`, `human_left`; JSON into scripts via `js_json()` + `| n`. Video fields on the form
  are labelled "coming soon" via `VIDEO_COMING_SOON` in `meeting_pages.py` (set False in Phase 4).
  Orchestrator's hand test found a hole: the old `/api/v1/fractals/web_auth?fractal_id=<id>` joins a
  new-flow meeting as `confirmed` and skips check-in. Fixed first thing in Phase 3.
  Not verified anywhere: real browser (no chromium here), real SMTP, real Telegram.

- Phase 3: old routes refuse new-flow meetings (409: `/web_auth` for strangers, `/join_fractal`, `/start_fractal`,
  `/start_round`, `/close_round`, `/promote_to_next_round`); members already in the meeting still pass
  `/web_auth`. New status `opening` (`meta.opening` = url, kind recorded|live, minutes, started_at) +
  host action `start_circles`; `services/embed.py` (allow-list YouTube/Vimeo); `services/guidance.py` +
  `GET /api/v1/guidance` + `static/guide_banner.js` (banner in `dashboard.html`, trusts client `user_id`
  like other old routes); `help_requests` table + "I'm stuck". Hooks for Phase 4: `#video-slot` in the
  `started` state of `templates/meeting_me.html`; `render()` in `routers/meeting_pages.py` takes `headers`,
  `FRAME_SRC` is where the Jitsi host goes in the CSP; `member_view()["circle"]` has round_level, group_id,
  circle_number, circle_count, others, round_ends_at; `member_view()["meeting"]` has video_provider,
  group_size, round_minutes, has_opening; host choices in `meeting_config(f)["video"]`; keep `ui_sig`
  stable while a call widget is open so polling does not reload it. The waiting-room "test your camera"
  hint appears only when `video.provider` is set AND `VIDEO_COMING_SOON` is False: **Phase 4 sets it False**.
  The banner works from numeric `user_id`, not the personal link: a join button there needs its own trust
  decision (prefer the personal page; banner may link to the personal page).
  Still open for Phase 5: `/test/*` and `/debug/*` routes of the old API act on any fractal id incl.
  meetings; the bot's `/close_round` is broken (undefined `fractal_id`); no CSP on most pages;
  practice link points at demo fractal 16 which exists only in the live DB.
  Behaviour change for OLD fractals worth knowing at merge: their start message text was fixed (it was
  only the first line), "Gold/Silver/Bronze" wording became "1st/2nd/3rd choice" in the UI, and
  `/web_auth` now re-reads user context for already-joined members.

- Phase 4: `services/video.py` (providers jitsi/link/none, room names, JWT, `ready()`), `services/video_wake.py`
  (heartbeat file, `wake_needed`), `POST /api/v1/meetings/{slug}/me/{token}/video` (JWT only here, never in
  page HTML), `personal_csp()` in `routers/meeting_pages.py`, host form video section, banner links to
  the personal page via `localStorage.fractal_me_path`. Host side: `/srv/apps/fractal/deploy/jitsi/ondemand.sh`
  + README "On demand" (cron line NOT installed: owner decision). Real on-demand test: start took ~4 s
  (containers existed), stop 11 s, app-built JWT accepted by the real Jitsi (6/6). Dev compose now has dummy
  `JITSI_*` (meet.dev.invalid); delete those lines to test the "Jitsi unconfigured" prod-like behaviour.
  For Phase 5: CSP only on the personal page; video endpoint has a per-person limit only; `?jwt=` in the
  new-tab URL lands in history and Jitsi nginx logs (acceptable: short-lived, one room); `/test/*` and
  `/debug/*` unguarded.
- Live DB backup taken before any deploy: box snap `20261223-1248-live-db-before-meetings-deploy`
  (`db.sql.gz`, 30 days; take a fresh one right before the real deploy). It is restored in the dev stack
  as database `fractal_live_copy` (dev db container, volume `fractal-dev_dev_db_data`) for the migration
  dry run in Phase 5.

## Status (orchestrator updates)

| Phase | What | Status |
|---|---|---|
| 0 | Jitsi infra files + root task | DONE 2026-12-23, verified. Root ran Task 1 the same day (cert issued, 6/6 JWT checks through TLS). Owner decision: Jitsi is left STOPPED and runs on demand (see Phase 4) |
| 1 | Core backend | DONE 2026-12-23, verified by orchestrator (119 passed, rerun independently; old test_simulate.py already broken before; snapshot box 20261223-1053-phase1-core-backend) |
| 2 | Web UI | DONE 2026-12-23, verified by orchestrator (205 passed rerun; pages + signup tried on dev server by hand; no real browser/SMTP/Telegram test; snapshot box phase2-web-ui) |
| 3 | Guided experience, opening video | DONE 2026-12-23, verified by orchestrator (400 passed rerun; bypass repro: 409 on web_auth/start_fractal/close_round, 0 members; old-style fractals unaffected; snapshot phase3-guidance-opening) |
| 4 | Video per Circle (+ on-demand Jitsi wake) | DONE 2026-12-23, verified by orchestrator (528 passed in one clean run; 22/22 on-demand script tests; Jitsi left stopped; snapshot phase4-video). Real browser call NOT tested |
| 5 | Integration, hardening, docs | DONE and verified 2026-12-23 (568 passed, 1 old collection error; see DEPLOY-meetings.md) |

## Deployed 2026-12-23
Merged to main (54a185f), image rebuilt, container re-created with APP_SECRET and ENV=production. Migration gave 21 fractals a slug. Smoke test on live passed (invite, host, ics, signup); test data removed. Cron for ondemand.sh installed (devuser). SMTP_HOST empty (mails go to outbox only). Telegram BOT_TOKEN is rejected by Telegram (401): bot disabled, owner said not needed now. DB snapshot: 20261223-1609-before-meetings-deploy-db.

---

# Demo (owner request 2026-12-23) — Phases 6 and 7

Owner: "To test the whole system I want a full interactive session." A public, scripted, playable demo at `/demo`
that runs on the REAL meeting code, with fun seeded content. Work in worktree `.worktrees/demo` (branch `demo-mode`,
from main 2026-12-23 after the deploy). Same rules as before: never edit `/srv/apps/fractal/app` (live, --reload),
never read `.env`, never touch live containers, dev stack = `docker-compose.dev.yml -p fractal-dev` (127.0.0.1:8031),
nothing committed by agents. Reuse everything that exists (meeting_service, guidance, notify, video, opening, poller).

## The script the owner wants (in order)
1. The user sees the INVITE page on screen and signs up. **No email needed in the demo** (name only; email optional).
2. "Time flies": the demo fast-forwards a few days (a visible "3 days later" moment; the reminders that WOULD have gone out
   are shown as a short list, nothing is sent). Then check-in opens (T-60 min) and the user presses **confirm / I'm coming**.
3. The meeting starts: a **short opening video in English with the talking puppet** (Phase 7; in Phase 6 use a
   placeholder text card behind the same `opening` hook so Phase 7 only swaps the content).
4. The user lands in a **Circle** (the user + 5 seeded people) and can make **one proposal**. When done, **2 proposals from
   others drop in** (staggered a few seconds apart, live). The user is **challenged to comment and rate** (guidance `rate`).
5. **Half time**: proposals are **locked** (real poller halfway → vote). The user picks 3 trusted people (`pick_reps`).
6. The round ends, representatives and best ideas are promoted. The user (always among the promoted in the demo) is now in the
   **new and LAST Circle** and gets only INFO: voting and comments continue until the most trusted members and ideas are
   collected. No proposal writing there.
7. End: "what you just saw" summary + button "Make your own meeting" (/m/new) + "Play again".
   If you see a step the owner will want that is missing, add it as an optional step and REPORT it.

**Two versions** (chosen on `/demo`): **Standard**, and **With video call** (same script). **Owner decision 2026-12-23: the call
is FAKED, not real Jitsi.** In the video version the Circle page shows "Join your Circle's call" and opens a **simulated call
screen**: a Jitsi-looking grid of tiles (the user's own tile with a camera-off silhouette and "You", plus the Circle's other
people as looping talking-puppet tiles, with name labels), a bottom toolbar (mic, camera, share, hand, hang up) that is
clickable but does nothing real, and a small honest label "Demo call, simulated". No real Jitsi, no JWT, no wake file, no cron,
no microphone/camera permission asked, nothing from video.py's real path is used by the demo. The real Jitsi stays as built
for real meetings and is NOT touched by the demo.

## Design decisions (orchestrator, by assumption)
- **A demo is a real meeting** created by a new `services/demo_service.py` with `meta.demo = true` and `meta.demo_version`.
  Seeded people are real users/members with NO contacts → nothing can be delivered. **Hard guard in `notify()`: a demo
  meeting never sends email/Telegram, whatever the settings** (test it).
- **Time machine = move the meeting's own schedule, not the clock.** "Fly forward by D" shifts `start_at` (and any stored round
  timestamps) EARLIER by D so that real `now` lands where the script wants (T-14d → T-3d → T-55min → T+0 → half time → end),
  then calls the real `meeting_service.run_schedule` / poller step with the real `now`. Real code paths, real reminders logic
  (delivery suppressed for demo), real check-in window, real halfway lock, real close/promotion. Keep a `meta.demo_log` of steps.
- **Director** = a floating bar on every demo page (invite, personal, Circle, results): "Step 3 of 9: <plain sentence>" and ONE
  big button for the next step (fast-forward, "start", "jump to half time", "end the round", "play again"). The director calls
  `POST /api/v1/demo/{slug}/{token}/step` (token = the demo user's personal token; the endpoint works ONLY for meetings with
  `meta.demo`, one step at a time, idempotent: pressing twice does nothing extra). Seeded people act through the SAME service
  functions real people use (create_proposal / comment / vote_*), staggered with small asyncio delays so the user sees things
  arrive; the Circle page polls (already does) so no websocket work is needed.
- **Circle UI**: use what the new flow already opens ("Open my Circle" → old dashboard with the user's id). Don't rebuild it.
  The banner (guidance) must show the right sentence at every step; fix wording where the demo shows it is unclear.
  Last-Circle INFO text goes into guidance (`promoted` / a new `final` state) and applies to real meetings too.
- **Fun seed content** (English, warm, silly, family-friendly, no real people/brands): a theme such as "The Great Lighthouse
  Question: what should our village do with the old lighthouse?". About 12 seeded people with funny names + short bios, 40+
  proposals and 60+ comments in a content file (`app/demo/content.py`, plain data, easy to edit), random but seeded choice so a
  run is repeatable (`--seed`). A second theme is welcome (e.g. "Pancake Parliament") if cheap.
- **Isolation/abuse**: `/demo` is public. Per-IP limit on starting demos (e.g. 5 per hour), global cap on live demos (e.g. 30),
  demos purged by the poller 24 h after creation (rows in every table they touch; use a tested `purge_demo()`); demos never
  appear in the old dashboard's lists or counts, never in any host/real listing; demo seeded users carry `is_demo` (or a
  clearly marked telegram_id prefix `demo-`). Real fractals must be 100% unaffected (test: the 21 old rows' counts).
- **Security**: demo endpoints are rejected for non-demo meetings (409/404), tokens compared with compare_digest, no token in
  logs (extend logredact if a new path carries one), CSP as on the other meeting pages (+ media-src 'self' in Phase 7).

## Phase 6 — Demo engine, director, seeded content, script steps 1–2 and 4–7 (opening = placeholder)
Deliver: demo_service (create / step / purge), content file, director bar + `/demo` start page + routes, notify guard, guidance
final-circle text, the two versions wired, tests, **`scripts/simulate_demo.py` that plays the whole script over HTTP for both
versions with the real director endpoint and asserts every screen's state (banner step per stage, proposals locked at half time,
2 other proposals arrive after the user's, nothing delivered, last-Circle info, purge works)**, docs section in DEPLOY-meetings.md.

## Phase 7 — Puppet opening + fake call screen + polish
- **Puppet**: project `/srv/apps/speak` (read its CLAUDE.md; DON'T edit that project). Use the real-time web pack
  (`./export_web.py puppet --into <worktree>/app/static/puppet`, size ~1.4 MB; check it is OK to commit, else document how to
  regenerate) and its `web/avatar.js` player (`SpeakAvatar.load`, `avatar.draw(ctx, level, ms, mood, round)`; level from an
  AnalyserNode on the narration audio). Narration = an **English** voice file in `app/static/demo/` (mp3/opus < 500 KB), made
  ONCE with a free local TTS: check Kokoro (talk's docs say port 8111, currently NOT listening), Piper with an English voice
  (the machine has only the Swedish Lisa; a public English voice model may be downloaded), else espeak-ng; no paid API, no
  secrets. Fallback if audio can't play: pre-rendered `speak` video (`./render.py puppet --audio narration.wav`, ~70 s per
  10 s of video, transparent webm; gestures `--wave` at the start, `--point`, `--open`, `--bow` at the end are welcome).
  Autoplay: start only after the user's "I'm coming"/"Watch" click; show a captions line under the puppet (accessibility, and
  for muted phones) and a Skip button. Playing completion enables "Go to my Circle".
- **Fake call screen** (replaces the old "Jitsi variant"; the real Jitsi is NOT started or used in Phase 7). **Owner, 2026-12-23:
  the puppet tiles are SYNCHRONISED, all the same loop length, NO SOUND at all, just fun.** One shared choreography clock for the
  whole grid (one `requestAnimationFrame` loop, `t = (now - t0) mod LOOP`, LOOP about 20-30 s, the loop seam invisible: every
  tile is at rest/smile at t=0). A choreography file (plain data, easy to edit, e.g. `app/static/demo/choreography.js`) lists per
  tile timed events. **Usually one tile speaks at a time, and in a few moments two speak at once (fun, like a real call)** (mouth moves, with gestures while speaking: point/open/feel/wave;
  a green speaking outline and the name label highlight on that tile), speakers take turns in a fixed order with short
  hand-overs; **all the other tiles at the same moment do silent reactions**: hand gestures, smile, think, laugh, nod-like head
  movement as the pack allows, never two laughs at the exact same moment on neighbouring tiles, spread them. Over a full loop
  every tile speaks at least once and everyone laughs at least once, ideally one shared big laugh near the end of the loop
  (everyone `laugh` for ~2 s) that leads into the loop start. The mouth of a speaker is driven by a synthetic envelope (smooth
  random level, pauses at the ends of "sentences"), NOT by audio: no `<audio>`, no AudioContext, no mic. The user's own
  tile: camera-off silhouette and "You". The user can press the toolbar's hand button: their tile shows a raised hand for a
  few seconds (nothing else happens). Check in the pack (`/srv/apps/speak/web/avatar.js`, `export_web.py`) which moods can run
  while speaking (`pray` can; check `wave`/`point`/`open`/`feel`/`laugh`) and design the choreography within what it supports;
  if a combination isn't possible, say so and use the nearest one. Preferred technique: the SAME real-time pack in several
  `<canvas>` tiles (one shared download of the pack, ~1.4 MB, cached), different tile background colours, name labels from the
  Circle's seeded people; fallback ONLY if the real-time player can't do it: `render.py` clips (same `--seconds` for all,
  `--speak`/gesture ranges per tile from the same choreography data; ~70 s of rendering per 10 s of video per tile, transparent
  webm, keep files small and note the sizes) played in `<video muted loop playsinline>` started together. Phone layout: 2 tiles per
  row; honour prefers-reduced-motion (static frame, no loop); pause when the tab is hidden; cheap on CPU (draw only changed tiles
  or at 25 fps). Owner: the puppets are just for fun and need not be exact; do NOT spend effort on checks or tests of the choreography
  (a trivial sanity test that the data loads and all events lie inside LOOP is enough).

### Narration text (English, ~45 s; edit lightly if needed, keep it plain)
"Hi, and welcome! I'm your guide. This is a Fractal Circle. Everyone in the meeting is split into small Circles of about five
people. In your Circle you write one idea. Then you read the other ideas, and you rate and comment on them. Halfway through,
the ideas are locked, and you pick the three people you trust most to speak for you. The most trusted people and the best ideas
move on to the next Circle, and then the next, until the whole group has found its best ideas. Nobody talks over anyone, and
everybody is heard. Ready? Let's meet your Circle!"

## Status (demo)
| Phase | What | Status |
|---|---|---|
| 6 | Demo engine, director, content, script | DONE 2026-12-23, verified by orchestrator (619 passed + 1 old error, simulate_demo 435 checks OK both versions; snapshot phase6-demo) |
| 7 | Puppet opening + FAKE call screen + polish | DONE 2026-12-23, verified by orchestrator (627 passed + 1 old error; simulate_demo 633 checks OK). DEPLOYED to live 2026-12-23 (merge e908d8d); live smoke OK, smoke demo purged; DB snapshot before-demo-deploy-db |

### Notes from Phase 6 (for the Phase 7 agent)
- Fake call: route `GET /demo/{slug}/call/{token}` = `demo_call_page` in `routers/demo_router.py`; template `app/templates/demo_call.html`
  (stub now); data `demo_service.call_info(db, fractal, member)` -> {you, people[{name,bio}], circle_number}; button `#demo-call-link`
  in `meeting_me.html` (inside `#video-slot`) and `#demo-bar-call` in the director bar. Video demos have provider "none" on purpose.
- Opening: browser hook `window.FMDemo.renderOpening(box, opening, done)` in `static/demo_director.js` (overlay `#demo-opening`);
  server data `demo_service._opening(fractal)` via `director_state()["opening"]` = {title, text, captions, version}.
- Demo content: `app/demo/content.py`. Step engine: `services/demo_service.py`. Simulation: `scripts/simulate_demo.py` (needs
  DEMO_START_PER_HOUR=1000, set in docker-compose.dev.yml). Run ONE pytest/simulation at a time (shared test DB `fractal_pytest`).
- Real-meeting behaviour changes in Phase 6: proposals refused server-side after half time for new-flow meetings; guidance `final`
  step for the last Circle; pick-reps comes before rating in the second half.
