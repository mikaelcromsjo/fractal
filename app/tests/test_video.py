"""services/video.py on its own: tokens, room names, link checks, provider fallbacks, readiness (no database)."""
import base64
import hashlib
import hmac
import json
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from config.settings import settings
from services import video

NOW = datetime(2027, 3, 10, 18, 30, tzinfo=timezone.utc)
SECRET = "dummy-jitsi-secret-for-tests"


@pytest.fixture
def configured(monkeypatch):
    monkeypatch.setattr(settings, "JITSI_DOMAIN", "meet.example.test")
    monkeypatch.setattr(settings, "JITSI_APP_ID", "fractal")
    monkeypatch.setattr(settings, "JITSI_JWT_SECRET", SECRET)


def decode(token):
    head, body, sig = token.split(".")
    pad = lambda s: s + "=" * (-len(s) % 4)
    return (json.loads(base64.urlsafe_b64decode(pad(head))), json.loads(base64.urlsafe_b64decode(pad(body))),
            sig, f"{head}.{body}")


def sign(signing_input, secret=SECRET):
    return base64.urlsafe_b64encode(hmac.new(secret.encode(), signing_input.encode(), hashlib.sha256).digest()).rstrip(b"=").decode()


# ---------------------------------------------------------------- token

def test_token_claims_match_the_reference_in_deploy_jitsi(configured):
    room = video.room_name(12, 0, 34)
    exp = NOW + timedelta(minutes=30) + video.TOKEN_GRACE
    token = video.make_jwt(room, "Ann", exp, now=NOW)
    head, claims, sig, signing_input = decode(token)
    assert head == {"alg": "HS256", "typ": "JWT"}
    assert claims["iss"] == "fractal" and claims["aud"] == "fractal"
    assert claims["sub"] == "meet.example.test"
    assert claims["room"] == room and claims["room"] != "*" and claims["room"] == claims["room"].lower()
    assert claims["context"] == {"user": {"name": "Ann"}}                 # a name, and no moderator claim anywhere
    assert "moderator" not in json.dumps(claims)
    assert claims["exp"] == int(exp.timestamp()) and claims["iat"] == int(NOW.timestamp())
    assert claims["nbf"] == claims["iat"] - 10
    assert sig == sign(signing_input)                                      # HS256 over the dummy secret, nothing else


def _reference_make_token(secret, app_id, room, name, *, ttl, domain, now):
    """Copy of make_token() in deploy/jitsi/check-jwt.py (the tested reference). Keep the two in step."""
    claims = {"iss": app_id, "aud": app_id, "sub": domain, "room": room, "iat": now, "nbf": now - 10, "exp": now + ttl,
              "context": {"user": {"name": name}}}
    b64u = lambda b: base64.urlsafe_b64encode(b).rstrip(b"=").decode()
    head = b64u(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
    body = b64u(json.dumps(claims, separators=(",", ":")).encode())
    sig = b64u(hmac.new(secret.encode(), f"{head}.{body}".encode(), hashlib.sha256).digest())
    return f"{head}.{body}.{sig}"


def test_token_is_byte_for_byte_what_check_jwt_make_token_makes(configured):
    room = "f1-r0-c1-abcdefgh"
    ours = video.make_jwt(room, "Ann", NOW + timedelta(seconds=600), now=NOW)
    theirs = _reference_make_token(SECRET, "fractal", room, "Ann", ttl=600, domain="meet.example.test",
                                   now=int(NOW.timestamp()))
    assert ours == theirs


def test_token_refuses_wildcard_and_mixed_case_rooms(configured):
    for bad in ("*", "", "F1-R0-C1-abcdefgh"):
        with pytest.raises(ValueError):
            video.make_jwt(bad, "Ann", NOW + timedelta(hours=1), now=NOW)


def test_name_is_cut_and_never_empty(configured):
    claims = decode(video.make_jwt("f1-r0-c1-aaaaaaaa", "x" * 200, NOW + timedelta(hours=1), now=NOW))[1]
    assert len(claims["context"]["user"]["name"]) == 40
    assert decode(video.make_jwt("f1-r0-c1-aaaaaaaa", "", NOW + timedelta(hours=1), now=NOW))[1]["context"]["user"]["name"] == "Guest"


def test_provider_room_for_sets_expiry_to_round_end_plus_15_minutes(configured):
    ends = NOW + timedelta(minutes=20)
    ctx = video.CircleCtx(5, 0, 9, ends, "Ann")
    call = video.room_for({"provider": "jitsi"}, ctx, NOW)
    assert call["provider"] == "jitsi" and call["room"] == video.room_name(5, 0, 9)
    claims = decode(call["jwt"])[1]
    assert claims["exp"] == int((ends + timedelta(minutes=15)).timestamp())
    assert call["url"] == f"https://meet.example.test/{call['room']}?jwt={call['jwt']}" and call["domain"] == "meet.example.test"


def test_token_still_useful_stops_15_minutes_after_the_round(configured):
    ends = NOW - timedelta(minutes=14)
    assert video.token_still_useful(video.CircleCtx(1, 0, 1, ends), NOW)
    assert not video.token_still_useful(video.CircleCtx(1, 0, 1, NOW - timedelta(minutes=15)), NOW)
    assert video.token_still_useful(video.CircleCtx(1, 0, 1, None), NOW)


# ---------------------------------------------------------------- room names

def test_room_names_are_deterministic_lowercase_and_per_circle_unique():
    a1, a2 = video.room_name(7, 0, 31), video.room_name(7, 0, 31)
    assert a1 == a2
    import re
    assert re.fullmatch(r"f7-r0-c31-[a-z2-7]{8}", a1)
    names = {video.room_name(7, lvl, grp) for lvl in range(3) for grp in range(1, 40)}
    assert len(names) == 3 * 39                                        # every (level, circle) has its own room
    assert video.room_name(8, 0, 31) != a1                              # another meeting, same numbers
    assert video.room_name(7, 0, 31).rsplit("-", 1)[1] != video.room_name(7, 0, 32).rsplit("-", 1)[1]


def test_room_suffix_depends_on_the_secret(monkeypatch):
    first = video.room_name(7, 0, 31)
    monkeypatch.setattr(settings, "APP_SECRET", "another-secret")
    assert video.room_name(7, 0, 31) != first


# ---------------------------------------------------------------- links

@pytest.mark.parametrize("value", [
    "javascript:alert(1)", "JaVaScRiPt:alert(1)", "data:text/html,<script>alert(1)</script>", "http://example.com/room",
    "ftp://example.com", "//example.com/x", "https:/example.com", "https://", "https://user:pw@example.com/x",
    "https://example.com@evil.io/", "https://example.com:8443/x", "https://localhost/x", "https://127.0.0.1/x",
    "https://[::1]/x", "https://2130706433/x", "https://10.0.0.5/x", "https://intranet/x", "https://printer.local/x",
    "https://exa mple.com", "https://example.com/a b", "https://example.com/\x00", "https://example.com\\@evil.io",
    "https://example.com/\"onmouseover=\"x", "https://example.com/<script>", "https://exämple.com/x",
    "https://-bad.example.com/", "https://" + "a" * 64 + ".com/", "https://example.com/" + "a" * 600, 12345, ["https://example.com"],
])
def test_hostile_links_are_refused(value):
    with pytest.raises(video.LinkError):
        video.validate_link(value)
    assert video.safe_link(value) is None


@pytest.mark.parametrize("value", [
    "https://meet.google.com/abc-defg-hij", "https://us02web.zoom.us/j/123456789?pwd=abc", "HTTPS://Example.COM/room",
    "https://teams.microsoft.com/l/meetup-join/19%3ameeting", "https://example.com:443/x", "https://xn--exmple-cua.com/x",
    "  https://jitsi.example.org/MyRoom  ",
])
def test_ordinary_https_links_are_accepted_as_plain_text_links(value):
    assert video.validate_link(value) == value.strip()


def test_empty_link_means_no_link():
    assert video.validate_link(None) is None and video.validate_link("") is None and video.validate_link("   ") is None


# ---------------------------------------------------------------- provider choice and fallbacks

def test_jitsi_choice_without_configuration_falls_back_quietly():
    with_link = {"provider": "jitsi", "rounds": "all", "link": "https://meet.google.com/abc-defg-hij"}
    assert video.effective(with_link) == ("link", "https://meet.google.com/abc-defg-hij")
    assert video.effective({"provider": "jitsi", "rounds": "all", "link": None}) == ("none", None)
    assert video.applies({"provider": "jitsi", "rounds": "all"}, 0) is False
    block = video.view_block({"provider": "jitsi", "rounds": "all"}, 0, in_circle=True)
    assert block["enabled"] is False and block["join_url"] is None
    call = video.room_for(with_link, video.CircleCtx(1, 0, 1, NOW, "Ann"), NOW)
    assert call["provider"] == "link" and call["jwt"] is None and call["url"] == with_link["link"]


def test_jitsi_with_configuration_keeps_the_link_as_backup(configured):
    cfg = {"provider": "jitsi", "rounds": "all", "link": "https://meet.google.com/abc-defg-hij"}
    assert video.effective(cfg) == ("jitsi", "https://meet.google.com/abc-defg-hij")
    block = video.view_block(cfg, 0, in_circle=True, room="r", is_ready=False)
    assert block["enabled"] and block["provider"] == "jitsi" and block["ready"] is False
    assert block["join_url"] is None and block["link"] == "https://meet.google.com/abc-defg-hij"
    assert block["link_host"] == "meet.google.com" and "Press Allow" in block["help"]


def test_view_block_never_contains_a_token(configured):
    cfg = {"provider": "jitsi", "rounds": "all"}
    text = json.dumps(video.view_block(cfg, 0, in_circle=True, room=video.room_name(1, 0, 1), is_ready=True))
    assert "jwt" not in text and "eyJ" not in text


def test_link_and_none_providers():
    cfg = {"provider": "link", "rounds": 2, "link": "https://example.com/call"}
    assert video.effective(cfg) == ("link", "https://example.com/call")
    assert video.effective({"provider": "link", "link": None}) == ("none", None)
    assert video.effective({"provider": "link", "link": "javascript:alert(1)"}) == ("none", None)   # a hand-edited row
    assert video.effective({"provider": "none", "link": "https://example.com/call"}) == ("none", None)
    assert video.effective(None) == ("none", None) and video.effective({"provider": "zoom"}) == ("none", None)
    block = video.view_block(cfg, 0, in_circle=True)
    assert block["join_url"] == "https://example.com/call" and block["room"] is None and block["ready"] is None


def test_rounds_boundaries():
    link = {"provider": "link", "link": "https://example.com/call"}
    assert all(video.applies({**link, "rounds": "all"}, lvl) for lvl in range(6))
    two = {**link, "rounds": 2}
    assert [video.applies(two, lvl) for lvl in range(4)] == [True, True, False, False]
    one = {**link, "rounds": 1}
    assert video.applies(one, 0) and not video.applies(one, 1)
    assert video.applies({**link, "rounds": 0}, 5) and video.applies({**link, "rounds": "banana"}, 5)   # unreadable = all
    assert not video.applies({"provider": "none", "rounds": "all"}, 0)
    assert not video.view_block(two, 2, in_circle=True)["enabled"]
    assert not video.view_block(two, 0, in_circle=False)["enabled"]


def test_bad_domain_counts_as_not_configured(monkeypatch):
    monkeypatch.setattr(settings, "JITSI_JWT_SECRET", "s")
    monkeypatch.setattr(settings, "JITSI_APP_ID", "fractal")
    for bad in ("https://meet.example.test", "meet.example.test/path", "meet example", "", "-x.com"):
        monkeypatch.setattr(settings, "JITSI_DOMAIN", bad)
        assert not video.jitsi_configured(), bad
    monkeypatch.setattr(settings, "JITSI_DOMAIN", "Meet.Example.Test")
    assert video.jitsi_configured() and video.jitsi_domain() == "meet.example.test"
    monkeypatch.setattr(settings, "JITSI_JWT_SECRET", "")
    assert not video.jitsi_configured()


# ---------------------------------------------------------------- readiness against a stub server

class _Stub(BaseHTTPRequestHandler):
    status = 200
    hits = 0

    def do_GET(self):
        type(self).hits += 1
        self.send_response(type(self).status)
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *args):
        pass


@pytest.fixture
def stub():
    _Stub.status, _Stub.hits = 200, 0
    server = HTTPServer(("127.0.0.1", 0), _Stub)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    video.reset_ready_cache()
    yield f"http://127.0.0.1:{server.server_port}", _Stub
    server.shutdown()
    server.server_close()
    video.reset_ready_cache()


@pytest.mark.asyncio
async def test_ready_is_true_only_on_200_and_cached_for_5_seconds(stub):
    base, handler = stub
    clock = [100.0]
    now = lambda: clock[0]
    assert await video.ready(base, clock=now) is True and handler.hits == 1
    handler.status = 502                       # nginx while the stack is stopped
    clock[0] += 4.9
    assert await video.ready(base, clock=now) is True and handler.hits == 1      # still the cached answer
    clock[0] += 0.2
    assert await video.ready(base, clock=now) is False and handler.hits == 2     # 5 s later: asked again
    handler.status = 200
    clock[0] += 6
    assert await video.ready(base, clock=now) is True


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [301, 403, 404, 500, 502, 503])
async def test_ready_is_false_for_anything_but_200(stub, status):
    base, handler = stub
    handler.status = status
    assert await video.ready(base) is False


@pytest.mark.asyncio
async def test_ready_never_raises_when_nothing_listens_or_unconfigured():
    video.reset_ready_cache()
    assert await video.ready("http://127.0.0.1:9") is False        # connection refused
    assert await video.ready() is False                             # no Jitsi configured: no request at all

    async def boom(url, timeout):
        raise TimeoutError

    video.reset_ready_cache()
    assert await video.ready("http://x.invalid", fetch=boom) is False
