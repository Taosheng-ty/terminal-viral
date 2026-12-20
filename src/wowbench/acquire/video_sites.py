"""YouTube, Bilibili and Douyin. From this network all three refuse anonymous media access
(YouTube bot check, Bilibili HTTP 412, Douyin "fresh cookies needed"), so without owner-supplied
cookies in ``secrets/cookies/<platform>.txt`` we only save public metadata (title, author,
description, thumbnail/cover) and queue the source for manual acquisition. Nothing here tries
to defeat those checks."""
from __future__ import annotations

import re
from pathlib import Path
from typing import Optional

from ..ingest import bilibili_ref, youtube_id
from . import ytdlp
from .base import Acq, Context, cookie_file
from .http import FetchError

YT_OEMBED = "https://www.youtube.com/oembed?url=https://www.youtube.com/watch?v={id}&format=json"
YT_THUMBS = ("https://i.ytimg.com/vi/{id}/maxresdefault.jpg", "https://i.ytimg.com/vi/{id}/hqdefault.jpg")
YT_TIMEDTEXT = "https://www.youtube.com/api/timedtext?v={id}&lang=en"
BILI_VIEW = "https://api.bilibili.com/x/web-interface/view?{q}"
BILI_HEADERS = {"Referer": "https://www.bilibili.com/", "Cookie": "buvid3=wowbench-anon"}


def _ytdlp_with_cookies(acq: Acq, url: str, cookies: Path, platform: str) -> Optional[str]:
    """Run yt-dlp with the owner's cookie file; register outputs. Returns error string or None."""
    files, err, shown = ytdlp.download(url, acq.dir, "video", cookies=cookies)
    for f in files:
        if f.suffix.lower() in (".mp4", ".webm", ".mkv"):
            acq.register_file(f, "downloaded_video", origin_url=url)
        elif f.suffix.lower() in (".vtt", ".srt"):
            acq.register_file(f, "subtitle", origin_url=url)
    acq.note(f"yt-dlp with owner-supplied cookies (secrets/cookies/{platform}.txt): {shown}")
    return err


def acquire_youtube(task, ctx: Context):
    acq = Acq(task, ctx, "youtube_oembed")
    vid = youtube_id(task.canonical_url)
    if not vid:
        from . import generic
        return generic.acquire(task, ctx)
    access, meta_err = "viewable", None
    desc = ""
    try:
        o = ctx.fetcher.get(YT_OEMBED.format(id=vid)).json()
        acq.title = o.get("title") or acq.title
        acq.author = o.get("author_name")
        acq.save_meta({"video_id": vid, "title": o.get("title"), "author_name": o.get("author_name"),
                       "author_url": o.get("author_url")})
    except FetchError as e:
        meta_err = f"oembed: {e}"
        access = "unavailable" if e.status in (400, 404) else "login_required" if e.status in (401, 403) else "unknown"
        if e.status in (401, 403):
            acq.note("oembed refused (embedding disabled, private or age-restricted video)")
    except ValueError:
        meta_err = "oembed: non-JSON"
    for t in YT_THUMBS:
        if acq.add_media(t.format(id=vid), "thumbnail", "thumbnail", min_bytes=2000):
            break
    # one-time probe per run: are captions reachable anonymously?
    with ctx.lock:
        probe_needed = "yt_captions" not in ctx.flags
        if probe_needed:
            ctx.flags["yt_captions"] = "pending"
    if probe_needed:
        try:
            r = ctx.fetcher.get(YT_TIMEDTEXT.format(id=vid))
            ctx.flags["yt_captions"] = "reachable" if len(r.content) > 50 else "empty response (captions not reachable anonymously)"
        except FetchError as e:
            ctx.flags["yt_captions"] = f"not reachable ({e})"
    acq.note(f"anonymous timedtext caption probe this run: {ctx.flags.get('yt_captions')}")
    acq.save_text(f"# {acq.title or ''}\n\nChannel: {acq.author or 'unknown'}\nVideo: https://www.youtube.com/watch?v={vid}\n\n"
                  "(Only oEmbed metadata is available; description, captions and video were not retrievable.)")
    ck = cookie_file("youtube")
    if ck:
        err = _ytdlp_with_cookies(acq, task.canonical_url, ck, "youtube")
        if acq.has_content_media():
            return acq.finish(access="viewable", source_kind="original")
        return acq.finish(access=access, acquisition="manual_required", source_kind="original",
                          error=f"yt-dlp with cookies failed: {err}")
    if access == "unavailable":
        return acq.finish(access=access, acquisition="failed", source_kind="original",
                          error=f"video not found ({meta_err})")
    return acq.finish(access=access, acquisition="manual_required", source_kind="original",
                      error="YouTube refuses anonymous media access from this IP (yt-dlp: 'Sign in to confirm "
                            "you're not a bot'); no secrets/cookies/youtube.txt present. Only title/author/thumbnail saved."
                            + (f" [{meta_err}]" if meta_err else ""))


def acquire_bilibili(task, ctx: Context):
    acq = Acq(task, ctx, "bilibili_view_api")
    ref = bilibili_ref(task.canonical_url)
    if not ref:
        acq.note("not a /video/ URL (opus/blackboard page); Bilibili pages return HTTP 412 to this network")
        try:
            ctx.fetcher.get(task.source_url, max_attempts=1)
            from . import generic
            return generic.acquire(task, ctx)
        except FetchError as e:
            return acq.finish(access="blocked", acquisition="manual_required", source_kind="original",
                              error=f"Bilibili page fetch: {e}; needs a browser session (secrets/cookies/bilibili.txt) or manual export")
    q = f"bvid={ref}" if ref.startswith("BV") else f"aid={ref[2:]}"
    access = "viewable"
    try:
        j = ctx.fetcher.get(BILI_VIEW.format(q=q), headers=BILI_HEADERS).json()
    except (FetchError, ValueError) as e:
        return acq.finish(access="blocked", acquisition="manual_required", source_kind="original",
                          error=f"bilibili view API: {e}")
    if j.get("code") != 0:
        code = j.get("code")
        gone = code in (-404, 62002, 62004, 62012)
        return acq.finish(access="unavailable" if gone else "blocked", acquisition="failed" if gone else "manual_required",
                          source_kind="original", error=f"bilibili view API code={code} message={j.get('message')}")
    d = j["data"]
    acq.title = d.get("title") or acq.title
    acq.author = (d.get("owner") or {}).get("name")
    if d.get("pic"):
        acq.add_media(d["pic"].replace("http://", "https://"), "cover", "cover", headers={"Referer": "https://www.bilibili.com/"})
    pages = d.get("pages") or []
    acq.save_text(f"# {acq.title}\n\nUP: {acq.author}\nbvid: {d.get('bvid')}  duration_s: {d.get('duration')}  "
                  f"pubdate: {d.get('pubdate')}  parts: {len(pages)}\n\n{d.get('desc') or ''}")
    acq.save_meta({"bvid": d.get("bvid"), "aid": d.get("aid"), "title": d.get("title"), "duration": d.get("duration"),
                   "pubdate": d.get("pubdate"), "owner_name": acq.author, "copyright": d.get("copyright"),
                   "pages": [{"cid": p.get("cid"), "part": p.get("part"), "duration": p.get("duration")} for p in pages]})
    acq.note(f"video duration {d.get('duration')}s, {len(pages)} part(s)")
    ck = cookie_file("bilibili")
    if ck:
        err = _ytdlp_with_cookies(acq, task.canonical_url, ck, "bilibili")
        if acq.has_content_media():
            return acq.finish(access="viewable", source_kind="original")
        return acq.finish(access=access, acquisition="manual_required", source_kind="original",
                          error=f"yt-dlp with cookies failed: {err}")
    return acq.finish(access=access, acquisition="manual_required", source_kind="original",
                      error="Bilibili video page returns HTTP 412 to anonymous clients on this network (yt-dlp fails); "
                            "no secrets/cookies/bilibili.txt present. Title, description and cover saved.")


def acquire_douyin(task, ctx: Context):
    acq = Acq(task, ctx, "douyin")
    ck = cookie_file("douyin")
    if ck:
        err = _ytdlp_with_cookies(acq, task.canonical_url, ck, "douyin")
        if acq.has_content_media():
            return acq.finish(access="viewable", source_kind="original")
        return acq.finish(access="login_required", acquisition="manual_required", source_kind="original",
                          error=f"yt-dlp with cookies failed: {err}")
    # single plain GET to record what an anonymous client sees (expected: JS challenge shell, no content)
    detail = ""
    try:
        r = ctx.fetcher.get(task.source_url, max_attempts=1)
        m = re.search(r"<title[^>]*>(.*?)</title>", r.text, re.S)
        t = (m.group(1).strip() if m else "")
        has_content = bool(t) and "验证" not in t and len(t) > 4
        if has_content:
            acq.title = t
            acq.save_text(f"# {t}\n\n(Douyin page title only; media requires a browser session.)")
        detail = "page returned real title" if has_content else "page is an anti-bot JS challenge shell with no post content"
    except FetchError as e:
        detail = f"page fetch: {e}"
    return acq.finish(access="blocked", acquisition="manual_required", source_kind="original",
                      error=f"Douyin requires fresh browser cookies ({detail}); no secrets/cookies/douyin.txt present.")
