# Root tasks for fractal

## Task 1 — self-hosted Jitsi at meet.ia-ai.se (video calls per Circle) [x] 2026-12-23

Goal: video calls for Fractal Circles on this machine (docs: `deploy/jitsi/README.md`). Only our
app can open rooms (JWT). Written and tested by devuser on 2026-12-23: the stack booted locally and
the JWT gate passed all six checks, also through a TLS nginx. What could not be tested without root
and a browser is listed at the end.

Cost: about 0.4 GB RAM idle (up to about 1.5 GB with several calls; containers are capped), about
2.2 GB disk for the images (disk is at 88%, 8.8 GB free). Nothing is running yet; the images are
already pulled and `deploy/jitsi/.env` already exists (devuser ran `setup.sh`).

Prerequisites (owner, outside the server):
- DNS: `*.ia-ai.se` is a wildcard that already resolves `meet.ia-ai.se` to `65.21.244.96`
  (checked with `dig +short meet.ia-ai.se @8.8.8.8`). Nothing to add unless the wildcard is removed.
- If a Hetzner Cloud firewall is attached to this server: allow inbound UDP 10000 (and 80/443,
  already open for the other sites). Media does not work without UDP 10000.

Everything below runs as root from `/srv/apps/fractal/deploy/jitsi`. Each step is safe to run twice.
Stop at the first failed check.

### Step 1 — host firewall (only if ufw is active)

```sh
ufw status | head -1
ufw status | grep -q inactive || ufw allow 10000/udp
```

Check: `ufw status | head -1` says `inactive`, or `ufw status | grep 10000` shows `10000/udp ALLOW`.
(Docker publishes the port itself and bypasses ufw, so this is belt and braces.)

### Step 2 — config and secrets (already done by devuser; repeating changes nothing)

```sh
cd /srv/apps/fractal/deploy/jitsi
sudo -u devuser ./setup.sh
```

Check: output ends with `.env exists, kept`, `config dirs ok` and three `app .env: ... present, kept`
lines. `stat -c %a .env` prints `600`. No secret is printed.

### Step 3 — start Jitsi

```sh
cd /srv/apps/fractal/deploy/jitsi
docker compose -p fractal-jitsi up -d
sleep 40
```

Checks:

```sh
docker compose -p fractal-jitsi ps --format '{{.Service}} {{.Status}}'
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8000/
python3 -I check-jwt.py
ss -lunp | grep ':10000 '
```

Expect: four lines `web|prosody|jicofo|jvb Up ...`; `200`; six `PASS` lines and `all checks passed`;
one UDP listener on `0.0.0.0:10000` (docker-proxy). Web must be reachable on 127.0.0.1:8000 only:
`ss -ltn | grep ':8000 '` shows `127.0.0.1:8000`, never `0.0.0.0:8000`.

### Step 4 — nginx, plain-HTTP vhost for the certificate

Only installs the bootstrap file if there is no certificate yet (so a repeat never overwrites the final vhost).

```sh
cd /srv/apps/fractal/deploy/jitsi
[ -e /etc/letsencrypt/live/meet.ia-ai.se/fullchain.pem ] || cp nginx-meet-bootstrap.conf /etc/nginx/sites-available/meet.ia-ai.se
ln -sf /etc/nginx/sites-available/meet.ia-ai.se /etc/nginx/sites-enabled/meet.ia-ai.se
nginx -t && systemctl reload nginx
```

Check: `nginx -t` says `syntax is ok` / `test is successful`;
`curl -s --resolve meet.ia-ai.se:80:127.0.0.1 http://meet.ia-ai.se/` prints
`meet.ia-ai.se is being set up` (bootstrap) or a `301` redirect (final vhost already installed).

### Step 5 — certificate

```sh
certbot certonly --nginx -d meet.ia-ai.se --non-interactive --keep-until-expiring
```

Check: `ls /etc/letsencrypt/live/meet.ia-ai.se/fullchain.pem` exists; `certbot certificates -d meet.ia-ai.se`
shows the domain and an expiry date about 90 days out. Renewal is automatic (certbot's timer).
If certbot fails, DNS or port 80 is the usual cause: `dig +short meet.ia-ai.se` must be `65.21.244.96`.

### Step 6 — final vhost

```sh
cd /srv/apps/fractal/deploy/jitsi
cp nginx-meet.conf /etc/nginx/sites-available/meet.ia-ai.se
nginx -t && systemctl reload nginx
```

Check: `nginx -t` ok. `include snippets/deny-svc.conf;` is in the 443 block of the installed file
(`grep -n deny-svc /etc/nginx/sites-available/meet.ia-ai.se`). Then:

```sh
curl -s -o /dev/null -w '%{http_code} %{redirect_url}\n' http://meet.ia-ai.se/
curl -s -o /dev/null -w '%{http_code}\n' https://meet.ia-ai.se/
curl -s -o /dev/null -w '%{http_code}\n' https://meet.ia-ai.se/external_api.js
curl -s -o /dev/null -w '%{http_code}\n' https://meet.ia-ai.se/_svc/x
cd /srv/apps/fractal/deploy/jitsi && python3 -I check-jwt.py --url https://meet.ia-ai.se
```

Expect: `301 https://meet.ia-ai.se/`; `200`; `200`; `404`; six `PASS` and `all checks passed`
(this goes through nginx, TLS and the websocket proxy).

### Not done by this task / cannot be checked from the server

- A real browser join with camera and microphone, and UDP 10000 reachable from the internet
  (needs a person with a browser, outside the server; the owner can test after Phase 4 or by opening
  a room with a token made by `make_token()` in `check-jwt.py`).
- The live `fractal` container does not use Jitsi yet. `JITSI_DOMAIN`, `JITSI_APP_ID` and
  `JITSI_JWT_SECRET` were appended to `/srv/apps/fractal/.env` by `setup.sh`; they only take effect
  when the new app code is deployed.

Rollback (takes Jitsi off the air, keeps the certificate and config):

```sh
cd /srv/apps/fractal/deploy/jitsi && docker compose -p fractal-jitsi down
rm -f /etc/nginx/sites-enabled/meet.ia-ai.se && nginx -t && systemctl reload nginx
```

Result (root, 2026-12-23): steps 1–6 done, every check passed.
- ufw inactive (no rule needed). `setup.sh` kept everything; `.env` is 600.
- Step 3: 4 containers up, web on 127.0.0.1:8000 only, UDP 10000 listening, 6/6 JWT PASS.
- Step 5: certificate for meet.ia-ai.se issued, expires 2027-03-23 (certbot timer renews). Final vhost installed; HTTP → 301 https, `/` 200, `/external_api.js` 200, `/_svc/x` 404, 6/6 JWT PASS through TLS + websocket proxy.
- Not tested (as the task says): a real browser join, and UDP 10000 from the internet (Hetzner Cloud firewall, if any).
- **Decision (owner, 2026-12-23): Jitsi runs on demand and starts cold.** The stack is left *stopped*
  (`docker compose -p fractal-jitsi stop`; restart policy `unless-stopped` keeps it stopped across reboots). It costs
  ~450 MB RAM while running (jvb 193M, jicofo 159M, prosody 56M, web 35M) and nothing while stopped.
  Cold start: `cd /srv/apps/fractal/deploy/jitsi && docker compose -p fractal-jitsi start` → fully ready (JWT join works)
  after ~15 s (web answers after ~3 s, so a client must wait/poll). Stop when the last call ends:
  `docker compose -p fractal-jitsi stop`. While stopped, meet.ia-ai.se answers 502 from nginx.
  **For the fractal session:** the app must start the stack when a Circle opens a call (devuser is in the docker group, no
  sudo needed), poll until ready, and stop it after N minutes with no participants. Not built yet.

