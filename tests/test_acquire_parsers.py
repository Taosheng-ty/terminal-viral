"""Offline tests for adapter parsing helpers (no network)."""
from wowbench.acquire import github, reddit, x
from wowbench.acquire.china_social import parse_initial_state, xhs_media, xhs_note_from_state
from wowbench.acquire.htmlutil import _srcset_best, embedded_refs, html_to_text, image_urls, media_urls, meta, soup_of
from wowbench.acquire.http import RateLimiter, guess_ext, host_interval
from wowbench.acquire.generic import guess_source_kind, looks_like_challenge
from wowbench.acquire import ytdlp
from wowbench.media import classify_media_type, parse_ffmpeg_info


def test_x_best_video_and_article():
    m = {"url": "https://v/default.mp4", "variants": [
        {"url": "https://v/pl.m3u8", "content_type": "application/x-mpegURL"},
        {"url": "https://v/lo.mp4", "bitrate": 256000, "content_type": "video/mp4"},
        {"url": "https://v/hi.mp4", "bitrate": 2176000, "content_type": "video/mp4"}]}
    assert x.best_video_url(m) == "https://v/hi.mp4"
    assert x.best_video_url({"url": "https://v/only.mp4"}) == "https://v/only.mp4"
    art = {"title": "T", "content": {"blocks": [{"text": "a", "type": "unstyled"}, {"text": " ", "type": "atomic"},
                                                {"text": "H", "type": "header-two"}]},
           "cover_media": {"media_info": {"original_img_url": "https://pbs/c.jpg"}}}
    assert x.article_text(art) == "# T\n\na\n\n## H"
    assert x.article_image_urls(art) == ["https://pbs/c.jpg"]


def test_reddit_gallery_video_audio():
    post = {"gallery_data": {"items": [{"media_id": "b"}, {"media_id": "a"}]},
            "media_metadata": {"a": {"status": "valid", "m": "image/png", "s": {"u": "https://preview.redd.it/a.png?width=1&amp;s=x"}},
                               "b": {"status": "valid", "m": "image/jpg", "s": {}},
                               "c": {"status": "failed"}}}
    assert reddit.gallery_urls(post) == ["https://i.redd.it/b.jpg", "https://preview.redd.it/a.png?width=1&s=x"]
    xp = {"crosspost_parent_list": [{"media": {"reddit_video": {"fallback_url": "https://v.redd.it/zz/DASH_720.mp4?source=fallback"}}}]}
    assert reddit.video_info(xp)["fallback_url"].startswith("https://v.redd.it/zz/")
    assert reddit.audio_candidates("https://v.redd.it/zz/DASH_720.mp4?source=fallback")[0] == "https://v.redd.it/zz/DASH_AUDIO_128.mp4"
    assert reddit.audio_candidates("https://v.redd.it/zz/CMAF_1080.mp4?source=fallback")[0] == "https://v.redd.it/zz/CMAF_AUDIO_128.mp4"
    assert reddit.video_info({"media": None}) is None


def test_xhs_tolerant_initial_state():
    html = ('<script>window.__INITIAL_STATE__={"global":{"a":undefined,"b":[undefined,1]},"note":{"noteDetailMap":{"abc":'
            '{"note":{"noteId":"abc","title":"T","desc":"D","imageList":[{"urlDefault":"http://img/1.jpg"}],'
            '"video":{"media":{"stream":{"h264":[{"masterUrl":"http://v/1.mp4"}]}}},"user":{"nickname":"n"}}}}}}</script>')
    st = parse_initial_state(html)
    assert st["global"] == {"a": None, "b": [None, 1]}
    note = xhs_note_from_state(st)
    assert note["title"] == "T"
    assert xhs_media(note) == (["https://img/1.jpg"], ["https://v/1.mp4"])
    assert parse_initial_state("<html>no state</html>") is None
    assert xhs_note_from_state({"note": {"noteDetailMap": {"x": {}}}}) is None


def test_html_helpers():
    html = """<html><head><title>T</title><meta property="og:title" content="OG T"><meta property="og:image" content="/og.png"></head>
    <body><nav>menu</nav><article><h1>Head</h1><p>Hello <a href="https://e.example/x">link</a></p>
    <img src="/img/a.jpg" width="800" height="600"><img src="/img/avatar.png"><img src="/tiny.png" width="32" height="32">
    <img data-src="https://cdn/e.png" src="data:image/gif;base64,AAAA">
    <a href="https://cdn/full.png"><img src="https://cdn/thumb.png"></a>
    <video><source src="/v/clip.mp4" type="video/mp4"></video><a href="/files/paper.pdf">pdf</a><a href="/a.mp3?x=1">audio</a>
    <iframe src="https://www.youtube.com/embed/abcdefghijk"></iframe>
    <blockquote class="twitter-tweet"><a href="https://twitter.com/u/status/123456789">t</a></blockquote>
    <iframe src="//player.bilibili.com/player.html?bvid=BV1N3UwzWEp2"></iframe>
    </article></body></html>"""
    soup = soup_of(html)
    m = meta(soup)
    assert m["og:title"] == "OG T" and m["title"] == "T"
    art = soup.find("article")
    assert image_urls(art, "https://s.example/p/") == ["https://s.example/img/a.jpg", "https://cdn/e.png", "https://cdn/full.png"]
    assert media_urls(art, "https://s.example/p/") == [("article_video", "https://s.example/v/clip.mp4"),
                                                       ("linked_document", "https://s.example/files/paper.pdf"),
                                                       ("linked_audio", "https://s.example/a.mp3?x=1")]
    refs = embedded_refs(soup, "https://s.example/p/")
    assert set(refs) == {"https://www.youtube.com/watch?v=abcdefghijk", "https://x.com/u/status/123456789",
                         "https://www.bilibili.com/video/BV1N3UwzWEp2"}
    text = html_to_text(art)
    assert "# Head" in text and "Hello link (https://e.example/x)" in text and "menu" not in text
    assert _srcset_best("https://a/b,w_424/x.png 424w, https://a/b,w_848/x.png 848w") == "https://a/b,w_848/x.png"


def test_github_markdown_media():
    md = ('![demo](assets/demo.gif) ![badge](https://img.shields.io/badge/x-y-blue) <img src="./img/a.png" width=300>\n'
          '![abs](https://github.com/o/r/blob/main/pic/b.jpg?raw=true) [vid](media/clip.mp4)\n'
          'https://github.com/user-attachments/assets/0a1b2c3d-0000-1111-2222-333344445555')
    imgs, vids = github.md_media(md, "https://raw.githubusercontent.com/o/r/HEAD/README.md", "")
    assert imgs == ["https://raw.githubusercontent.com/o/r/HEAD/assets/demo.gif",       # markdown images first,
                    "https://raw.githubusercontent.com/o/r/main/pic/b.jpg",             # blob URL -> raw URL,
                    "https://raw.githubusercontent.com/o/r/HEAD/img/a.png"]             # then <img> tags; badge dropped
    assert vids == ["https://raw.githubusercontent.com/o/r/HEAD/media/clip.mp4",
                    "https://github.com/user-attachments/assets/0a1b2c3d-0000-1111-2222-333344445555"]
    assert github.parse("https://github.com/o/r")["kind"] == "repo"
    p = github.parse("https://github.com/o/r/blob/main/cases/av.md")
    assert (p["kind"], p["ref"], p["path"]) == ("blob", "main", "cases/av.md")
    assert github.parse("https://github.com/o/r/issues/3")["kind"] == "other"


def test_rate_limiter_spaces_requests_per_host():
    now = [0.0]
    slept = []
    rl = RateLimiter(interval_fn=lambda h: 1.0 if h == "big.example" else 2.5, clock=lambda: now[0],
                     sleep=lambda s: (slept.append(round(s, 3)), now.__setitem__(0, now[0] + s)))
    assert rl.wait("big.example") == 0
    rl.wait("big.example"); rl.wait("big.example")
    assert slept == [1.0, 1.0]
    assert rl.wait("small.example") == 0                 # different host is independent
    rl.wait("small.example")
    assert slept[-1] == 2.5
    assert host_interval("i.ytimg.com") == 1.0 and host_interval("tiny-blog.example") > 1.0
    assert host_interval("arctic-shift.photon-reddit.com") >= 1.5


def test_misc_classifiers():
    assert guess_ext("https://pbs.twimg.com/media/abc?format=jpg&name=orig") == ".jpg"
    assert guess_ext("https://v/x", "video/mp4") == ".mp4"
    assert guess_ext("https://e/x.PNG?z=1") == ".png"
    assert classify_media_type("a.mp4") == "video" and classify_media_type("a.webp") == "image"
    assert classify_media_type("a.bin", "audio/mpeg") == "audio" and classify_media_type("a.pdf") == "document"
    assert guess_source_kind("www.techradar.com") == "secondary" and guess_source_kind("zenn.dev") == "original"
    assert guess_source_kind("random.example") == "unknown"
    assert looks_like_challenge(200, "Just a moment...", 5000, "")
    assert not looks_like_challenge(200, "A normal article", 5000, "<html>")
    assert ytdlp.looks_blocked("ERROR: [youtube] x: Sign in to confirm you’re not a bot")
    cmd = ytdlp.build_cmd("https://e/v", __import__("pathlib").Path("/tmp/o"), cookies=None)
    assert "--cookies" not in cmd and "--no-playlist" in cmd


def test_parse_ffmpeg_banner():
    banner = """Input #0, mov,mp4,m4a,3gp,3g2,mj2, from 'x.mp4':
  Duration: 00:01:30.05, start: 0.000000, bitrate: 1226 kb/s
  Stream #0:0[0x1](und): Video: h264 (High) (avc1 / 0x31637661), yuv420p(tv, bt709, progressive), 1280x720 [SAR 1:1 DAR 16:9], 1094 kb/s, 30 fps, 30 tbr, 15360 tbn (default)
  Stream #0:1[0x2](und): Audio: aac (LC) (mp4a / 0x6134706D), 44100 Hz, stereo, fltp, 128 kb/s (default)"""
    info = parse_ffmpeg_info(banner)
    assert info["duration_seconds"] == 90.05 and (info["width"], info["height"]) == (1280, 720)
    assert info["has_audio"] and info["has_video"] and info["fps"] == 30.0 and info["vcodec"] == "h264"
    silent = parse_ffmpeg_info("Duration: 00:00:05.00\n Stream #0:0: Video: vp9, yuv420p, 640x360, 25 fps")
    assert silent["has_audio"] is False and silent["width"] == 640


def test_reddit_dash_manifest_and_meta_refresh():
    mpd = ("<MPD><BaseURL>CMAF_480.mp4</BaseURL><BaseURL>CMAF_1080.mp4</BaseURL><BaseURL>CMAF_AUDIO_64.mp4</BaseURL>"
           "<BaseURL>CMAF_AUDIO_128.mp4</BaseURL></MPD>")
    v, a = reddit.dash_renditions(mpd, "https://v.redd.it/zz")
    assert v == ["https://v.redd.it/zz/CMAF_1080.mp4", "https://v.redd.it/zz/CMAF_480.mp4"]
    assert a[0] == "https://v.redd.it/zz/CMAF_AUDIO_128.mp4"
    from wowbench.acquire.generic import meta_refresh_target
    html = '<head><noscript><META http-equiv="refresh" content="0;URL=https://github.com/o/r"></noscript></head>'
    assert meta_refresh_target(html) == "https://github.com/o/r"
    assert meta_refresh_target("<html><body>plain</body></html>") is None


def test_tiers_shared_between_modules():
    from wowbench import audit
    from wowbench.acquire import base
    assert audit.PRIMARY_ROLES == base.PRIMARY_ROLES and audit.ARTICLE_ROLES == base.ARTICLE_ROLES
    assert not (base.CONTENT_ROLES & base.CONTEXT_ROLES)
    assert {"thumbnail", "og_image", "cover"} <= base.CONTEXT_ROLES
