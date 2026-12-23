# Jitsi for Fractal Circles (meet.ia-ai.se)

Self-hosted Jitsi Meet used for one video call per Circle. Only our app can open rooms: every join
needs a JWT that the app signs with a shared secret. No Jitsi accounts, no guests, no lobby.

Not tracked by git: `.env` (secrets) and `cfg/` (runtime config) are in `.git/info/exclude`.

## What runs

Four official images from `ghcr.io/jitsi`, pinned to release `stable-11653` (change
`JITSI_IMAGE_VERSION` in `.env` to update; do not use `unstable`). Compose project name: `fractal-jitsi`.

| container | job | port |
|---|---|---|
| `web` | nginx + the Jitsi page, plain HTTP | `127.0.0.1:8000` only |
| `prosody` | XMPP server, does the JWT check | internal |
| `jicofo` | conference focus | internal |
| `jvb` | video bridge (media) | UDP `10000` on all interfaces |

The host nginx (`nginx-meet.conf`) terminates TLS and proxies to `127.0.0.1:8000`, websockets
included. Jitsi has no TLS of its own here. Disabled: guests, lobby, breakout rooms, recording,
livestream, transcription, etherpad, prejoin page, welcome page, deep links.

## Cost (measured 2026-12-23, idle, 1 test room)

- RAM: web 28 MB, prosody 67 MB, jicofo 140 MB, jvb 177 MB = about 0.4 GB idle. Hard limits
  (`mem_limit`): web 192m, prosody 256m, jicofo 384m, jvb 768m (JVM heaps: jicofo 192m, jvb 512m). Plan for
  up to about 1.5 GB while several Circles are in a call. JVB is an SFU: every participant uploads one
  stream, so 4-7 people per Circle is light on CPU but needs about 1-2 Mbit/s per person each way.
- Disk: images about 2.2 GB (web 361 MB, prosody 170 MB, jicofo 757 MB, jvb 869 MB as listed by
  docker). `cfg/` stays small. The machine had 11 GB free before the pull.

## Files

- `docker-compose.yml`: the stack (derived from the official docker-jitsi-meet compose file).
- `setup.sh`: idempotent. Creates `.env` (mode 600) with generated passwords and `JWT_APP_SECRET`,
  creates `cfg/` dirs, and appends `JITSI_DOMAIN`, `JITSI_APP_ID`, `JITSI_JWT_SECRET` to the app's
  `../../.env` only if absent. Never prints a secret.
- `nginx-meet-bootstrap.conf`: port-80-only vhost so certbot can issue the certificate.
- `nginx-meet.conf`: final vhost (80 -> 443, proxy to 8000, websocket upgrade).
- `check-jwt.py`: stdlib smoke test of the JWT gate (see Testing).
- `ondemand.sh`: the cron job that starts Jitsi when the app asks for it and stops it when nobody needs it (see On demand).
- Install steps for root: `../../root.md`, Task 1.

## Start / stop / update

```sh
cd /srv/apps/fractal/deploy/jitsi
./setup.sh                                   # once, safe to repeat
docker compose -p fractal-jitsi up -d        # start (also applies compose/.env changes)
docker compose -p fractal-jitsi ps           # all four Up
docker compose -p fractal-jitsi logs -f prosody
docker compose -p fractal-jitsi down         # stop and remove containers (cfg/ and .env stay)
# update: set JITSI_IMAGE_VERSION in .env to a new release tag, then
docker compose -p fractal-jitsi pull && docker compose -p fractal-jitsi up -d
```

Changing `JWT_APP_SECRET` means changing it in `.env` here AND `JITSI_JWT_SECRET` in the app's
`.env`, then `docker compose -p fractal-jitsi up -d` (prosody is recreated) and restarting the app.

## How the app signs a token (Phase 4)

HS256 JWT, secret = `JITSI_JWT_SECRET` (the same value as `JWT_APP_SECRET` here). Header
`{"alg":"HS256","typ":"JWT"}`. Claims:

| claim | value |
|---|---|
| `iss` | `fractal` (= `JITSI_APP_ID`; must match, else refused) |
| `aud` | `fractal` (same; must match, else refused) |
| `sub` | `meet.ia-ai.se` (= `JITSI_DOMAIN`; sent for correctness, not enforced: `JWT_ENABLE_DOMAIN_VERIFICATION` is off) |
| `room` | the exact room name, lower case, e.g. `f12-r1-c3-ab12cd34`. The token only works for that room. `*` means any room: never use it |
| `exp` | unix time; the token is only checked when joining, so use round end + 15 min |
| `nbf` / `iat` | optional, now - 10 s / now |
| `context.user.name` | the display name shown to others (first name) |
| `context.user.moderator` | omit (or `false`); nobody needs moderator rights |

Reference implementation: `make_token()` in `check-jwt.py` (stdlib only, about 15 lines).

Embedding in a page (browser):

```js
const api = new JitsiMeetExternalAPI("meet.ia-ai.se", {
  roomName: "<same room as in the token>",
  jwt: "<token>",
  parentNode: document.querySelector("#call"),
  configOverwrite: { prejoinConfig: { enabled: false } },
});
```

`https://meet.ia-ai.se/external_api.js` is served by the container (checked: 200).

## Testing without a browser

`check-jwt.py` speaks XMPP over WebSocket exactly like the page and needs only python3:

```sh
python3 -I check-jwt.py                                    # against 127.0.0.1:8000
python3 -I check-jwt.py --url https://meet.ia-ai.se        # through nginx and TLS, once installed
```

It checks: no token, bad signature, wrong audience and expired token are refused; a valid token can
create and join its own room but not another one. It reads the secret from `.env` and never prints it.

For a local test without touching the real config dir and without opening UDP to the internet:

```sh
export CONFIG=/var/tmp/work/fractal.test/cfg JVB_BIND_IP=127.0.0.1
mkdir -p $CONFIG/{web,storage/web,prosody/config,prosody/prosody-plugins-custom,storage/prosody,jicofo,jvb}
docker compose -p fractal-jitsi up -d && sleep 40 && python3 -I check-jwt.py
docker compose -p fractal-jitsi down
```

Not testable without a real browser and the public DNS/UDP path: camera/microphone, audio/video
actually flowing, UDP 10000 reachable from the internet (a call only works if it is).

## On demand: Jitsi starts only when a meeting needs it (Phase 4)

Jitsi costs about 0.4 GB RAM while it runs and this machine is small, so the stack stays STOPPED by default
and is started shortly before a call is needed. While it is stopped `https://meet.ia-ai.se` answers 502.

How it works:

1. The app (a container that must not hold the Docker socket) writes a *heartbeat file*,
   `/dbdata/jitsi_wanted.json` inside the container = `/srv/apps/fractal/data/jitsi_wanted.json` on the host:
   `{"until": "<iso utc>", "reason": "meeting 12: starts within 15 minutes", "written": "<iso utc>"}`.
   The poller (every 60 s) rewrites it with `until = now + 20 min` while some meeting with Jitsi video is
   (a) in check-in or opening and within 15 minutes of its start, or (b) running with a video round open or
   whose round ended less than 15 minutes ago. When nothing needs a call it does not touch the file.
2. `ondemand.sh` (cron, every minute, as devuser) reads the file. `until` in the future (and the file less than
   1 hour old) and the stack not fully up -> `docker compose -p fractal-jitsi start` (`up -d` if the containers
   were removed). File missing, expired, unparsable or stale and something is running -> `stop`.
   Nothing to do = silent. One line per action in `ondemand.log` (cut to its last 100 lines above 200 KB).
   `flock` makes overlapping runs harmless.
3. The call page asks the app for the call when the person presses "Join your Circle's call". While
   `GET https://meet.ia-ai.se/` does not answer 200 yet, the page says "The call room is starting, one
   moment..." and asks again every 3 seconds. After 90 seconds it offers the host's own link, if there is one.
   Measured cold start: see the test notes below.

If the app cannot write the file (wrong mount, full disk) it logs once and carries on: people see the waiting
message and then the fallback. To keep Jitsi up by hand (for example for a test): `date -u -d '+30 min'
+%Y-%m-%dT%H:%M:%S+00:00` into a file of the same shape, or stop the cron job and `docker compose -p
fractal-jitsi up -d`.

### Install the cron job (owner, as devuser)

The exact line (one line, every minute):

```
* * * * * cd /srv/apps/fractal/deploy/jitsi && ./ondemand.sh
```

Install (safe to repeat: it adds the line only when it is not there yet):

```sh
( crontab -l 2>/dev/null | grep -vF 'deploy/jitsi && ./ondemand.sh'; echo '* * * * * cd /srv/apps/fractal/deploy/jitsi && ./ondemand.sh' ) | crontab -
crontab -l | grep ondemand          # expect exactly one line
```

Uninstall:

```sh
crontab -l | grep -vF 'deploy/jitsi && ./ondemand.sh' | crontab -
docker compose -p fractal-jitsi -f /srv/apps/fractal/deploy/jitsi/docker-compose.yml stop    # if you want it stopped now
```

Check that it works: `tail -f /srv/apps/fractal/deploy/jitsi/ondemand.log` (silent while nothing happens);
`cat /srv/apps/fractal/data/jitsi_wanted.json` (exists only after a meeting needed a call).
The `data/` directory and the file are written by the app container as root with mode 644, so the cron job can read it.

### Testing the script

`scripts/test_ondemand.sh` in the app repository runs `ondemand.sh` against a FAKE `docker` (start, stop,
no-op, expired, garbage, stale, lock held, failures, log cut) and never touches the real stack:
`bash scripts/test_ondemand.sh` from the repository root. Variables for tests: `JITSI_WAKE_FILE`, `DOCKER`,
`JITSI_PROJECT`, `ONDEMAND_LOG`, `ONDEMAND_LOCK`, `ONDEMAND_NOW`.

### Token in the new-tab link

The "Can't see the call? Open it in a new tab" link is `https://meet.ia-ai.se/<room>?jwt=<token>`. The token is
made when the person presses the button, is valid for that one room until the round ends + 15 minutes, and
appears in the browser history and in Jitsi's web server log. That is the documented way Jitsi takes a token;
the room name is not guessable, and the link is useless for any other room.

## Known limits

- Media goes over UDP 10000 only. A person on a network that blocks UDP (some offices, hotels) gets
  no audio/video. No TURN server is set up; that is a possible later addition.
- Browsers use Jitsi's public STUN server for 2-person peer-to-peer calls (default `P2P_STUN_SERVERS`).
  Set `P2P_STUN_SERVERS` for the `web` service if that is not acceptable.
- Anyone holding a valid token can open its room until `exp`; the room name is not guessable
  (random part) and the token is per person, but a leaked link is a leaked room.
- Rooms are created by jicofo on demand. A valid token for room A makes jicofo create an empty room
  B if someone asks, but the holder cannot enter it (verified).
