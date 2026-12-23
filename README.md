# ❄️ Fractal Circle

> Collective decision-making that scales like a snowflake — small circles discuss, vote, and hand their best ideas and a representative up to the next round, until one Circle holds the distilled result.

[![Live Demo](https://img.shields.io/badge/demo-fractal.ia--ai.se-5fd4e8?style=for-the-badge)](https://fractal.ia-ai.se)
[![FractalCircles.org](https://img.shields.io/badge/fractalcircles.org-learn%20more-5fd4e8?style=for-the-badge)](https://fractalcircles.org)
[![ia-ai.se](https://img.shields.io/badge/ia--ai.se-website-5fd4e8?style=for-the-badge)](https://ia-ai.se)

---

## What is this?

A structured group-decision tool, built as both a **Telegram Mini App** and a **standalone web app**. Groups of any size split into small Circles (4-8 people) to propose ideas, discuss, and vote. The top proposals and a chosen representative from each Circle advance to the next round, repeating until a single Circle holds the final, distilled result.

**Meetings (new).** A host sets up a meeting in a minute at `/m/new` and shares one link. People sign up with an email address (or from Telegram), get reminders, check in during the last hour, and when the meeting starts the people who checked in are sorted into Circles. Optional: an opening video (YouTube / Vimeo) before the Circles form, and a video call per Circle (self-hosted Jitsi). Every screen says what to do next; no one needs an account or a password.

- Private, anonymous voting: 1-10 proposal scoring, comment ratings
- 1st / 2nd / 3rd choice for who speaks for the Circle each round
- A guided banner: one sentence and one button for the next thing to do
- "I'm stuck" button that tells the host, which Circle it is
- Full round history once a Fractal ends
- Works inside Telegram or as a plain web app: no install

Old-style Fractals (created before the meeting flow, or by the old Telegram form) keep working exactly as before.

## How a meeting runs

1. **Host** opens `/m/new`, fills in name, start time, round length, Circle size, and optionally an opening video and video calls. Gets an **invite link** (`/m/<slug>`) and a private **host link** (`/m/<slug>/host/<token>`).
2. **People** open the invite page, type an email (or press "Open in Telegram"), and get a mail with their **personal link** (`/m/<slug>/me/<token>`). Reminders go out 2 weeks, 3 days, 1 day before (a person only gets the ones still ahead when they signed up).
3. **Check-in** opens 60 minutes before the start (the host can change the length) and closes 5 minutes after the start. One big "I'm coming" button on the personal page. Only people who checked in are sorted.
4. **Start.** Fewer than the minimum checked in: the meeting is postponed and the host is asked for a new time. Otherwise the opening video plays (if there is one) and then the Circles form. Each person gets a message with their Circle.
5. **Rounds.** Half-way the round moves to voting; at the end the poller scores it and the chosen people go up to the next round, until one Circle is left and the meeting closes.

The poller (`services/fractal_service.check_fractals`, every 60 s, started by `main.py`) does all the timing. Every step is idempotent: a restart, `--reload` or two runs at once never send a message twice.

## Try it: the demo

Open `/demo` on the site in any browser, on a phone too, and press **Start the standard demo** (or **Start the demo with video**). You play a whole meeting alone with made-up people, in about ten minutes; a guide at the bottom of the screen says what to do. **On a phone:** type or scan the address in the phone's browser, no app and no account are needed; turn the sound on to hear the puppet's welcome (the words are also shown as captions, so a muted phone works too). Nothing is sent to anyone and the demo is deleted after a day. Developer notes: `DEPLOY-meetings.md`, section 11.

## Stack

FastAPI · PostgreSQL · aiogram (Telegram bot) · vanilla JS + Mako templates · plain SMTP for email · self-hosted Jitsi (optional)

## Running it

```bash
docker compose up -d
```

Settings come from `.env` (gitignored, never commit real values) **and** the `environment:` list in `docker-compose.yml`: the container only sees the keys that list passes through.

| Key | What |
|---|---|
| `BOT_TOKEN`, `DATABASE_URL`, `TEST_DATABASE_URL` | as before |
| `ENV` | `production` on the server (default in the compose file). `development` lets `APP_SECRET` be empty (a random secret per process: links break at each restart) |
| `APP_SECRET` | **required in production.** Signs host and personal links. Long and random; never change it while meetings are planned (every link would stop working). Generate: `python3 -c "import secrets; print(secrets.token_urlsafe(48))"` |
| `SMTP_HOST`, `SMTP_PORT` (587), `SMTP_USER`, `SMTP_PASSWORD`, `EMAIL_FROM` | email. `SMTP_HOST` empty = emails are only written to the `outbox` table (dev / test mode). `EMAIL_FROM` like `Fractal Circle <meetings@yourdomain>`. Port 465 = TLS, otherwise STARTTLS |
| `JITSI_DOMAIN`, `JITSI_APP_ID`, `JITSI_JWT_SECRET` | video calls per Circle. All three empty = the "own video rooms" option is off and meetings use a pasted call link or no video. Setup in `deploy/jitsi/README.md` |
| `JITSI_WAKE_FILE` | where the app writes the "a call is coming" heartbeat (default `/dbdata/jitsi_wanted.json` = `./data/jitsi_wanted.json` on the host) |

### Video (how it works)

Jitsi runs only when needed (about 450 MB RAM). The poller writes the heartbeat file from 15 minutes before a meeting with video until 15 minutes after its last video round. A cron job on the host (`deploy/jitsi/ondemand.sh`, every minute) reads the file and starts or stops the Jitsi stack. The app never touches Docker. When a person presses "Join your Circle's call", the app checks their personal link, makes a short-lived token for **their own Circle's room only**, and the page opens the call. While Jitsi starts (about 15 s cold) the page says so and retries; after 90 seconds it shows the host's fallback link if there is one. Install and uninstall of the cron line: `deploy/jitsi/README.md` ("On demand") and `DEPLOY-meetings.md`.

### Dev stack and tests

```bash
docker compose -f docker-compose.dev.yml -p fractal-dev up -d          # app on 127.0.0.1:8031, own database, dummy bot token
docker compose -f docker-compose.dev.yml -p fractal-dev exec -T app python -m pytest -o anyio_backend=asyncio -q --continue-on-collection-errors
docker compose -f docker-compose.dev.yml -p fractal-dev exec -T app python scripts/simulate_meeting.py   # the flow, step by step
docker compose -f docker-compose.dev.yml -p fractal-dev exec -T app python scripts/simulate_full.py      # 12 and 40 people through every round
docker compose -f docker-compose.dev.yml -p fractal-dev exec -T app python scripts/migration_dryrun.py   # new code on a copy of the live DB (rolled back)
docker compose -f docker-compose.dev.yml -p fractal-dev down                                              # keeps the volume
```

`tests/test_simulate.py` has a collection error that predates the meeting work (ignored with `--continue-on-collection-errors`).

### Forgetting a person

```bash
docker exec fractal python scripts/forget_email.py someone@example.com          # dry run: counts only
docker exec fractal python scripts/forget_email.py someone@example.com --yes    # does it
```

Removes their email contacts, stored mails, notification rows and "I'm stuck" rows, and anonymises their user row (Circles and proposals that already exist stay, under "Deleted person"). Every email carries a "Stop emails for this meeting" link (and a `List-Unsubscribe` header).

### Project layout

- `app/services/meeting_service.py`: the meeting flow (create, sign up, check in, host actions, schedule, forget)
- `app/services/notify.py`, `messages.py`: one `notify()` for every channel (Telegram, email, web push); all message text is in `messages.py`. A new chat app (WhatsApp, Discord) is one new adapter class
- `app/services/tokens.py`: signed links; `video.py`, `video_wake.py`: calls and the heartbeat; `embed.py`: opening video allow-list; `httpguard.py`, `logredact.py`, `ratelimit.py`: hardening
- `app/routers/meetings_router.py`: JSON API `/api/v1/meetings`; `meeting_pages.py`: the pages `/m/...`
- `app/templates/meeting_*.html`, `app/static/meeting*.js|css`: the pages (no build step, no inline scripts)
- `deploy/jitsi/`: the Jitsi stack, on-demand script; `DEPLOY-meetings.md`: the deploy checklist; `PLAN-meetings.md`: how it was planned

For the user manual see `documention`; for what is still open see `todo.txt`.

---

<div align="center">

[ia-ai.se](https://ia-ai.se) · [mikael.cromsjo@gmail.com](mailto:mikael.cromsjo@gmail.com)

</div>
