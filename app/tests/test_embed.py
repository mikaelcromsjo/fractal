"""services/embed.py: pasted video addresses -> safe iframe addresses. Pure, no database."""
import pytest

from services import embed
from services.embed import EmbedError, Video, embed_url, parse_video_url, safe_embed, watch_url

YT = "dQw4w9WgXcQ"


@pytest.mark.parametrize("url,expected", [
    (f"https://www.youtube.com/watch?v={YT}", Video("youtube", YT)),
    (f"https://youtube.com/watch?v={YT}&t=42s&list=PL123", Video("youtube", YT)),
    (f"https://m.youtube.com/watch?feature=share&v={YT}", Video("youtube", YT)),
    (f"https://youtu.be/{YT}", Video("youtube", YT)),
    (f"https://youtu.be/{YT}?si=abc123", Video("youtube", YT)),
    (f"https://www.youtube.com/shorts/{YT}", Video("youtube", YT)),
    (f"https://www.youtube.com/live/{YT}?feature=share", Video("youtube", YT)),
    (f"https://www.youtube.com/embed/{YT}", Video("youtube", YT)),
    (f"https://www.youtube-nocookie.com/embed/{YT}", Video("youtube", YT)),
    (f"  HTTPS://WWW.YOUTUBE.COM/watch?v={YT}  ", Video("youtube", YT)),     # case and spaces around
    (f"https://www.youtube.com:443/watch?v={YT}", Video("youtube", YT)),
    ("https://vimeo.com/76979871", Video("vimeo", "76979871")),
    ("https://vimeo.com/76979871/abcdef1234", Video("vimeo", "76979871", "abcdef1234")),
    ("https://player.vimeo.com/video/76979871", Video("vimeo", "76979871")),
    ("https://player.vimeo.com/video/76979871?h=abcdef1234&autoplay=1", Video("vimeo", "76979871", "abcdef1234")),
    ("https://vimeo.com/channels/staffpicks/76979871", Video("vimeo", "76979871")),
    ("https://vimeo.com/event/123456", Video("vimeo", "123456", None, vimeo_event=True)),
])
def test_accepted_addresses(url, expected):
    assert parse_video_url(url) == expected


HOSTILE = [
    "javascript:alert(1)",
    "JaVaScRiPt:alert(1)//https://www.youtube.com/watch?v=" + YT,
    "data:text/html,<script>alert(1)</script>",
    "data:text/html;base64,PHNjcmlwdD5hbGVydCgxKTwvc2NyaXB0Pg==",
    "vbscript:msgbox(1)",
    "file:///etc/passwd",
    "ftp://youtube.com/watch?v=" + YT,
    f"http://www.youtube.com/watch?v={YT}",                              # not https
    f"//www.youtube.com/watch?v={YT}",                                   # no scheme
    f"www.youtube.com/watch?v={YT}",                                     # no scheme
    f"https://youtube.com.evil.io/watch?v={YT}",                         # look-alike: allowed name is only a prefix
    f"https://www.youtube.com.evil.io/watch?v={YT}",
    f"https://evil.io/www.youtube.com/watch?v={YT}",                     # allowed name only in the path
    f"https://evil.io/?next=https://www.youtube.com/watch?v={YT}",       # ... or in the query
    f"https://evil.io/watch?v={YT}#www.youtube.com",
    f"https://notyoutube.com/watch?v={YT}",                              # suffix of another name
    f"https://myvimeo.com/76979871",
    f"https://vimeo.com.evil.io/76979871",
    f"https://youtube.com@evil.io/watch?v={YT}",                         # userinfo trick: the real host is evil.io
    f"https://www.youtube.com@evil.io/watch?v={YT}",
    f"https://evil.io@www.youtube.com/watch?v={YT}",                     # userinfo on an allowed host: still refused
    f"https://user:pass@www.youtube.com/watch?v={YT}",
    f"https://www.youtube.com:8443/watch?v={YT}",                        # odd port
    f"https://www.youtube.com:80/watch?v={YT}",
    f"https://www.youtube.com:evil/watch?v={YT}",
    f"https://www.youtube.com\\@evil.io/watch?v={YT}",                   # backslash tricks
    f"https://evil.io\\.youtube.com/watch?v={YT}",
    f"https://www.youtube.com/watch?v={YT}\n<script>",                   # newline / markup
    f"https://www.youtube.com/watch?v={YT}\"onload=\"alert(1)",
    f"https://www.youtube.com/watch?v={YT}'><img src=x>",
    f"https://www.youtube.com/watch?v=<script>alert(1)</script>",
    "https://www.youtube.com/watch?v=short",                             # id of the wrong shape
    "https://www.youtube.com/watch?v=" + YT + "AAAA",
    "https://www.youtube.com/watch?v=../../etc/passwd",
    "https://www.youtube.com/watch",                                     # no video
    "https://www.youtube.com/",
    "https://www.youtube.com/@somechannel/live",                         # a channel, not one video
    "https://www.youtube.com/results?search_query=" + YT,
    f"https://www.youtube.com/redirect?q=https://evil.io&v={YT}",
    "https://vimeo.com/",
    "https://vimeo.com/user12345",
    "https://vimeo.com/channels/staffpicks",
    "https://player.vimeo.com/video/notanumber",
    "https://wwwуoutube.com/watch?v=" + YT,                         # Cyrillic y: look-alike letters
    "https://www.youtubе.com/watch?v=" + YT,
    "https://ｗww.youtube.com/watch?v=" + YT,                        # full-width w
    "https://[::1]/watch?v=" + YT,
    "https://127.0.0.1/watch?v=" + YT,
    "https://localhost/watch?v=" + YT,
    "https://",
    "https:///watch?v=" + YT,
    "",
    "   ",
    "https://www.youtube.com/watch?v=" + YT + "&x=" + "a" * 600,         # too long
    None,
    123,
    ["https://www.youtube.com/watch?v=" + YT],
]


@pytest.mark.parametrize("url", HOSTILE)
def test_hostile_or_unusable_addresses_are_refused(url):
    with pytest.raises(EmbedError) as caught:
        parse_video_url(url)
    assert str(caught.value)                      # always a sentence the host can read
    assert safe_embed(url) is None                # and the page-side helper never raises


def test_error_messages_are_plain_words():
    with pytest.raises(EmbedError) as caught:
        parse_video_url("https://evil.io/x")
    assert "YouTube or Vimeo" in str(caught.value)
    with pytest.raises(EmbedError) as caught:
        parse_video_url("http://www.youtube.com/watch?v=" + YT)
    assert "https://" in str(caught.value)
    with pytest.raises(EmbedError) as caught:
        parse_video_url("https://www.youtube.com/")
    assert "one specific video" in str(caught.value)


def test_youtube_embed_uses_nocookie_and_only_the_validated_id():
    video = parse_video_url(f"https://www.youtube.com/watch?v={YT}&autoplay=0&evil=%22%3E%3Cscript%3E&list=PL1")
    src = embed_url(video, "recorded", 0)
    assert src.startswith(f"https://www.youtube-nocookie.com/embed/{YT}?")
    assert "evil" not in src and "script" not in src and "list" not in src
    assert "autoplay=1" in src and "start=" not in src


def test_recorded_video_starts_where_the_opening_is_now():
    video = Video("youtube", YT)
    assert "start=95" in embed_url(video, "recorded", 95.9)
    assert "start=" not in embed_url(video, "recorded", 0)
    assert "start=" not in embed_url(video, "recorded", -30)
    assert f"start={embed.MAX_OFFSET_SECONDS}" in embed_url(video, "recorded", 10 ** 9)   # capped
    assert embed_url(Video("vimeo", "76979871"), "recorded", 120).endswith("#t=120s")


def test_live_stream_never_gets_a_start_offset():
    assert "start=" not in embed_url(Video("youtube", YT), "live", 600)
    assert "#t=" not in embed_url(Video("vimeo", "76979871"), "live", 600)


def test_vimeo_embed_addresses():
    assert embed_url(Video("vimeo", "76979871", "abcdef1234"), "live").startswith(
        "https://player.vimeo.com/video/76979871?h=abcdef1234&")
    assert embed_url(Video("vimeo", "123456", None, vimeo_event=True)) == "https://vimeo.com/event/123456/embed"


def test_every_embed_address_is_https_on_an_allowed_frame_origin():
    videos = [Video("youtube", YT), Video("vimeo", "1"), Video("vimeo", "1", "abcdef"), Video("vimeo", "1", None, True)]
    for video in videos:
        for kind in embed.KINDS:
            src = embed_url(video, kind, 50)
            assert any(src.startswith(origin + "/") for origin in embed.FRAME_ORIGINS), src


def test_watch_urls_and_csp():
    assert watch_url(Video("youtube", YT)) == f"https://www.youtube.com/watch?v={YT}"
    assert watch_url(Video("vimeo", "76979871", "abcdef1234")) == "https://vimeo.com/76979871/abcdef1234"
    csp = embed.csp_frame_src()
    assert csp.startswith("frame-src ") and "youtube-nocookie.com" in csp and "player.vimeo.com" in csp
    assert "*" not in csp and "http:" not in csp


def test_iframe_attributes_are_set_up_for_video():
    assert "autoplay" in embed.IFRAME_ALLOW and "fullscreen" in embed.IFRAME_ALLOW
    for flag in ("allow-scripts", "allow-same-origin"):
        assert flag in embed.IFRAME_SANDBOX
    assert "allow-top-navigation" not in embed.IFRAME_SANDBOX and "allow-forms" not in embed.IFRAME_SANDBOX
    assert embed.IFRAME_REFERRER == "strict-origin-when-cross-origin"


def test_safe_embed_for_templates():
    got = safe_embed(f"https://youtu.be/{YT}", "recorded", 30)
    assert got["src"].endswith("start=30") and got["watch_url"] == f"https://www.youtube.com/watch?v={YT}"
    assert safe_embed(f"https://youtu.be/{YT}", "nonsense", 30)["kind"] == "recorded"   # unknown kind -> recorded
    assert safe_embed("https://evil.io/x") is None
