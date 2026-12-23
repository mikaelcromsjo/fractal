#!/usr/bin/env python3
"""Smoke test of the Jitsi JWT gate, stdlib only (no browser, no media).

Opens XMPP-over-WebSocket connections to the Jitsi web container (what the browser does) and checks:
  1. no token                      -> refused
  2. token with wrong signature    -> refused
  3. token with wrong audience     -> refused
  4. expired token                 -> refused
  5. valid token for room A        -> authenticated AND allowed to join room A
  6. valid token for room A        -> NOT allowed to join room B
It also prints how to build a token (see make_token) that the app (Phase 4) must send.

Usage:  ./check-jwt.py [--url http://127.0.0.1:8000 | https://meet.ia-ai.se] [--host meet.ia-ai.se] [--insecure]
Reads JWT_APP_ID / JWT_APP_SECRET from ./.env (never printed). Exit code 0 = all checks passed.
"""
import argparse
import base64
import hashlib
import hmac
import json
import os
import re
import socket
import ssl
import struct
import sys
import time
import urllib.parse

HERE = os.path.dirname(os.path.abspath(__file__))
INSECURE = False  # --insecure: accept a self-signed certificate (tests only)
XMPP_DOMAIN = "meet.jitsi"  # internal XMPP domain of the docker stack (not the public host name)
MUC = "muc." + XMPP_DOMAIN


def b64u(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def make_token(secret: str, app_id: str, room: str, name: str = "Test User", *,
               aud=None, ttl: int = 600, domain: str = "meet.ia-ai.se") -> str:
    """HS256 JWT in the exact shape the app must produce."""
    now = int(time.time())
    claims = {
        "iss": app_id,
        "aud": aud or app_id,
        "sub": domain,
        "room": room,
        "iat": now,
        "nbf": now - 10,
        "exp": now + ttl,
        "context": {"user": {"name": name}},
    }
    head = b64u(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
    body = b64u(json.dumps(claims, separators=(",", ":")).encode())
    sig = b64u(hmac.new(secret.encode(), f"{head}.{body}".encode(), hashlib.sha256).digest())
    return f"{head}.{body}.{sig}"


class WS:
    """Minimal RFC 6455 client for the XMPP subprotocol (text frames only)."""

    def __init__(self, url: str, host_header: str):
        u = urllib.parse.urlparse(url)
        https = u.scheme in ("https", "wss")
        self.sock = socket.create_connection((u.hostname, u.port or (443 if https else 80)), timeout=8)
        if https:
            ctx = ssl.create_default_context()
            if INSECURE:
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE
            self.sock = ctx.wrap_socket(self.sock, server_hostname=host_header)
        path = u.path + ("?" + u.query if u.query else "")
        key = base64.b64encode(os.urandom(16)).decode()
        req = (f"GET {path} HTTP/1.1\r\nHost: {host_header}\r\nUpgrade: websocket\r\n"
               f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n"
               f"Sec-WebSocket-Protocol: xmpp\r\nOrigin: https://{host_header}\r\n\r\n")
        self.sock.sendall(req.encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                break
            buf += chunk
        head, _, self.buf = buf.partition(b"\r\n\r\n")
        self.status = int(head.split(b" ", 2)[1]) if head else 0

    def send(self, text: str):
        data = text.encode()
        mask = os.urandom(4)
        n = len(data)
        hdr = bytes([0x81])
        if n < 126:
            hdr += bytes([0x80 | n])
        elif n < 65536:
            hdr += bytes([0x80 | 126]) + struct.pack(">H", n)
        else:
            hdr += bytes([0x80 | 127]) + struct.pack(">Q", n)
        self.sock.sendall(hdr + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))

    def _need(self, n):
        while len(self.buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise EOFError
            self.buf += chunk
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def recv(self, timeout=4.0):
        """Next text frame or None on timeout / close."""
        self.sock.settimeout(timeout)
        try:
            b1, b2 = self._need(2)
            opcode, n = b1 & 0x0F, b2 & 0x7F
            if n == 126:
                n = struct.unpack(">H", self._need(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", self._need(8))[0]
            payload = self._need(n)
        except (socket.timeout, EOFError, OSError):
            return None
        if opcode == 8:
            return None
        return payload.decode(errors="replace")

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


OPEN = f'<open xmlns="urn:ietf:params:xml:ns:xmpp-framing" to="{XMPP_DOMAIN}" version="1.0"/>'


def attempt(base_url, host, token, room, join_room):
    """Returns (authenticated: bool, joined: bool, detail: str)."""
    q = {"room": room}
    if token:
        q["token"] = token
    ws_url = base_url.replace("http", "ws", 1)  # http -> ws, https -> wss
    ws = WS(ws_url + "/xmpp-websocket?" + urllib.parse.urlencode(q), host)
    try:
        if ws.status != 101:
            return False, False, f"websocket handshake status {ws.status}"
        ws.send(OPEN)
        ws.recv()  # <open/>
        ws.recv()  # <stream:features/>
        ws.send('<auth xmlns="urn:ietf:params:xml:ns:xmpp-sasl" mechanism="ANONYMOUS"/>')
        reply = ws.recv() or ""
        if "<success" not in reply:
            m = re.search(r"<(not-authorized|not-allowed|malformed-request|[a-z-]+)/>", reply)
            return False, False, "auth refused: " + (m.group(1) if m else (reply[:80] or "connection closed"))
        ws.send(OPEN)
        ws.recv()
        ws.recv()
        ws.send('<iq type="set" id="b1" xmlns="jabber:client"><bind xmlns="urn:ietf:params:xml:ns:xmpp-bind"/></iq>')
        ws.recv()
        # Like the browser: ask jicofo (focus) to create the conference, then join the MUC.
        ws.send(f'<iq type="set" id="c1" to="focus.{XMPP_DOMAIN}" xmlns="jabber:client">'
                f'<conference xmlns="http://jitsi.org/protocol/focus" machine-uid="check-jwt" '
                f'room="{join_room}@{MUC}"/></iq>')
        conf = ""
        for _ in range(4):
            m = ws.recv(timeout=5)
            if m is None:
                break
            conf = m
            if 'id="c1"' in m or "id='c1'" in m:
                break
        if 'type="error"' in conf or "type='error'" in conf:
            m = re.search(r"<(forbidden|not-allowed|not-authorized|[a-z-]+) xmlns=.urn:ietf:params:xml:ns:xmpp-stanzas", conf)
            return True, False, "conference refused: " + (m.group(1) if m else "error")
        ws.send(f'<presence to="{join_room}@{MUC}/tester" xmlns="jabber:client">'
                '<x xmlns="http://jabber.org/protocol/muc"/></presence>')
        deadline = time.time() + 6
        while time.time() < deadline:
            msg = ws.recv(timeout=max(0.2, deadline - time.time()))
            if msg is None:
                break
            if 'code="110"' in msg or "code='110'" in msg:
                return True, True, "joined room " + join_room
            if 'type="error"' in msg or "type='error'" in msg:
                m = re.search(r"<(forbidden|not-allowed|not-authorized|[a-z-]+) xmlns=.urn:ietf:params:xml:ns:xmpp-stanzas", msg)
                return True, False, "join refused: " + (m.group(1) if m else "error")
        return True, False, "join: no confirmation"
    finally:
        ws.close()


def load_env():
    env = {}
    path = os.path.join(HERE, ".env")
    if os.path.exists(path):
        for line in open(path):
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.rstrip("\n").split("=", 1)
                env[k] = v
    return env


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://127.0.0.1:8000")
    ap.add_argument("--host", default="meet.ia-ai.se")
    ap.add_argument("--insecure", action="store_true", help="do not verify the TLS certificate (tests only)")
    a = ap.parse_args()
    global INSECURE
    INSECURE = a.insecure
    env = load_env()
    secret, app_id = env.get("JWT_APP_SECRET"), env.get("JWT_APP_ID", "fractal")
    if not secret:
        print("JWT_APP_SECRET missing in .env (run ./setup.sh)")
        return 2
    room_a, room_b = "f1-r1-c1-testaaaa", "f1-r1-c2-testbbbb"
    good = make_token(secret, app_id, room_a)
    checks = [
        ("no token refused", None, room_a, room_a, lambda au, jo: not au and not jo),
        ("wrong signature refused", make_token("x" * 40, app_id, room_a), room_a, room_a, lambda au, jo: not au and not jo),
        ("wrong audience refused", make_token(secret, app_id, room_a, aud="other"), room_a, room_a, lambda au, jo: not au and not jo),
        ("expired token refused", make_token(secret, app_id, room_a, ttl=-3600), room_a, room_a, lambda au, jo: not au and not jo),
        ("valid token joins its own room", good, room_a, room_a, lambda au, jo: au and jo),
        ("valid token cannot join another room", good, room_a, room_b, lambda au, jo: not jo),
    ]
    failed = 0
    for name, token, room, join, ok in checks:
        try:
            au, jo, detail = attempt(a.url, a.host, token, room, join)
        except Exception as e:  # noqa: BLE001
            au, jo, detail = False, False, f"error {type(e).__name__}"
        good_result = ok(au, jo)
        failed += 0 if good_result else 1
        print(f"{'PASS' if good_result else 'FAIL'}  {name}  [{detail}]")
    print("all checks passed" if not failed else f"{failed} check(s) FAILED")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
