"""Reddit posts via the arctic-shift public archive API (anonymous reddit.com JSON is 403 from
this network). Media is fetched from Reddit's own CDNs (i.redd.it / preview.redd.it / v.redd.it).
Only the post itself is collected; if the URL is a comment permalink, that single comment's text
is added. No comment threads, no user profiles."""
from __future__ import annotations

import html
import re
from typing import Optional

from ..ingest import reddit_ref
from ..media import merge_av, probe
from .base import Acq, Context
from .http import FetchError

POSTS = "https://arctic-shift.photon-reddit.com/api/posts/ids?ids={id}"
OEMBED = "https://www.reddit.com/oembed?url={url}"
COMMENTS = "https://arctic-shift.photon-reddit.com/api/comments/ids?ids={id}"
REMOVED = {"[removed]", "[deleted]", "[ Removed by Reddit ]", "[removed by reddit]"}
IMG_LINK_RE = re.compile(r"https?://(?:preview|i)\.redd\.it/[^\s)\]\"<>]+", re.I)
_MIME_EXT = {"image/jpg": "jpg", "image/jpeg": "jpg", "image/png": "png", "image/gif": "gif", "image/webp": "webp"}


def gallery_urls(post: dict) -> list[str]:
    """Full-size URLs for gallery / inline images from ``media_metadata`` (keeps gallery order)."""
    mm = post.get("media_metadata") or {}
    order = [it.get("media_id") for it in ((post.get("gallery_data") or {}).get("items") or [])]
    ids = [i for i in order if i in mm] + [i for i in mm if i not in order]
    out = []
    for mid in ids:
        m = mm.get(mid) or {}
        if m.get("status") not in (None, "valid"):
            continue
        s = m.get("s") or {}
        u = s.get("u") or s.get("gif") or s.get("mp4")
        if u:
            out.append(html.unescape(u))
        elif m.get("m") in _MIME_EXT:
            out.append(f"https://i.redd.it/{mid}.{_MIME_EXT[m['m']]}")
    return out


def video_info(post: dict) -> Optional[dict]:
    for holder in (post, *(post.get("crosspost_parent_list") or [])):
        for key in ("media", "secure_media"):
            rv = ((holder.get(key) or {}).get("reddit_video")) or {}
            if rv.get("fallback_url"):
                return rv
    return None


def dash_renditions(mpd: str, base: str) -> tuple[list[str], list[str]]:
    """(video URLs best-first, audio URLs best-first) from a v.redd.it DASH manifest."""
    names = re.findall(r"<BaseURL>([^<]+)</BaseURL>", mpd)
    def num(n):
        m = re.search(r"_(\d+)\.mp4", n)
        return int(m.group(1)) if m else 0
    vids = sorted({n for n in names if "AUDIO" not in n.upper() and n.endswith(".mp4")}, key=num, reverse=True)
    auds = sorted({n for n in names if "AUDIO" in n.upper()}, key=num, reverse=True)
    return [f"{base}/{n}" for n in vids], [f"{base}/{n}" for n in auds]


def audio_candidates(fallback_url: str) -> list[str]:
    base = fallback_url.split("?")[0].rsplit("/", 1)[0]
    names = ["DASH_AUDIO_128.mp4", "DASH_AUDIO_64.mp4", "DASH_audio.mp4", "audio"]
    if "/CMAF_" in fallback_url:      # newer uploads use CMAF-named renditions
        names = ["CMAF_AUDIO_128.mp4", "CMAF_AUDIO_64.mp4"] + names[:2]
    return [f"{base}/{n}" for n in names]


def acquire(task, ctx: Context):
    acq = Acq(task, ctx, "reddit_arcticshift")
    ref = reddit_ref(task.canonical_url) or reddit_ref(task.source_url)
    if not ref:
        acq.note("URL is a reddit user/subreddit page, not a post; profiles and listings are out of scope - skipped without a request")
        return acq.finish(access="unknown", acquisition="not_attempted", source_kind="unknown",
                          error="skipped: not a post URL (profile/listing lead)")
    pid, cid = ref
    try:
        data = ctx.fetcher.get(POSTS.format(id=pid), max_attempts=3).json().get("data") or []
    except (FetchError, ValueError) as e:
        return acq.finish(access="unknown", acquisition="failed", source_kind="original",
                          error=f"arctic-shift posts API: {e}")
    if not data:
        # reddit.com itself answers 403 to anonymous clients on this network, so the archive is the only
        # permitted route to the body; a miss usually means the post is too recent to be archived.
        # Reddit's official oEmbed endpoint still confirms existence and gives title + author.
        exists = None
        try:
            o = ctx.fetcher.get(OEMBED.format(url=task.source_url.split("?")[0]), max_attempts=1).json()
            acq.title = o.get("title") or acq.title
            acq.author = f"u/{o['author_name']}" if o.get("author_name") else None
            exists = True
            acq.save_text(f"# {acq.title or ''}\n\n{acq.author or ''}\n\n(Only the title/author from Reddit oEmbed are "
                          "available; the post body and media were not retrievable.)")
        except FetchError as e:
            exists = False if e.status in (404, 410) else None
        except ValueError:
            pass
        if exists is False:
            return acq.finish(access="unavailable", acquisition="failed", source_kind="original",
                              error="post not found: absent from arctic-shift archive and Reddit oEmbed returns 404")
        return acq.finish(access="blocked", acquisition="manual_required", source_kind="original",
                          error="post id not in the arctic-shift archive and reddit.com returns HTTP 403 to anonymous "
                                "clients from this IP" + ("; oEmbed confirms the post exists (title saved)" if exists else "")
                                + "; needs a signed-in browser or Reddit API credentials")
    post = data[0]
    acq.title = post.get("title") or acq.title
    acq.author = f"u/{post.get('author')}" if post.get("author") else None
    acq.original_url = "https://www.reddit.com" + post["permalink"] if post.get("permalink") else acq.original_url
    selftext = html.unescape(post.get("selftext") or "")
    removed = selftext.strip() in REMOVED or bool(post.get("removed_by_category"))

    # --- media
    rv = video_info(post)
    if rv:
        v = acq.add_media(rv["fallback_url"].split("?")[0], "post_video", "post_video_01")
        dash_audio: list[str] = []
        if v is None and rv.get("dash_url"):
            # the advertised fallback rendition is sometimes missing; read the post's own DASH manifest
            try:
                vids, dash_audio = dash_renditions(ctx.fetcher.get(html.unescape(rv["dash_url"]), max_attempts=1).text,
                                                   rv["fallback_url"].split("?")[0].rsplit("/", 1)[0])
                for u in vids[:3]:
                    v = acq.add_media(u, "post_video", "post_video_01")
                    if v is not None:
                        acq.note("fallback rendition missing; used a rendition listed in the post's DASH manifest")
                        break
            except FetchError as e:
                acq.note(f"DASH manifest not readable: {e}")
        if v is not None and rv.get("has_audio") is not False and not rv.get("is_gif"):
            merged = False
            for au in (dash_audio or audio_candidates(rv["fallback_url"])):
                try:
                    a = ctx.fetcher.download(au, acq.dir, "dash_audio_tmp", min_bytes=1024)
                except FetchError:
                    continue
                vpath = ctx.repo_root / v.local_path
                out = acq.dir / "post_video_01_with_audio.mp4"
                rec = merge_av(vpath, a.path, out)
                a.path.unlink(missing_ok=True)
                if rec["returncode"] == 0 and out.exists() and probe(out).get("has_audio"):
                    # keep the muxed file as the post video; the video-only DASH stream is redundant
                    acq.files.remove(v)
                    mf = acq.register_file(out, "post_video", origin_url=rv["fallback_url"].split("?")[0])
                    acq.note(f"v.redd.it serves video and audio as separate streams; muxed losslessly (stream copy): {rec['cmd']}")
                    if mf is None:
                        acq.files.append(v)
                    else:
                        vpath.unlink(missing_ok=True)      # identical video bitstream now lives in the muxed file
                    merged = True
                else:
                    out.unlink(missing_ok=True)
                break
            if not merged:
                acq.note("v.redd.it audio stream not obtained; saved video is video-only")
    for i, u in enumerate(gallery_urls(post), 1):
        acq.add_media(u, "post_image", f"post_image_{i:02d}")
    url = html.unescape(post.get("url_overridden_by_dest") or post.get("url") or "")
    if re.search(r"^https?://i\.redd\.it/", url):
        if url.lower().split("?")[0].endswith((".mp4", ".gifv")):
            acq.add_media(url, "post_video", "post_video_link")
        else:
            acq.add_media(url, "post_image", "post_image_link")
    elif url and "reddit.com" not in url and "redd.it" not in url:
        acq.add_ref(url)
        acq.note("link post: external URL recorded in embedded_refs (not fetched by the reddit adapter)")
    for i, u in enumerate(dict.fromkeys(IMG_LINK_RE.findall(selftext)), 1):
        acq.add_media(html.unescape(u), "post_image", f"post_inline_image_{i:02d}")
    for xp in post.get("crosspost_parent_list") or []:
        for i, u in enumerate(gallery_urls(xp), 1):
            acq.add_media(u, "post_image", f"crosspost_image_{i:02d}")
        if xp.get("selftext") and not selftext:
            selftext = html.unescape(xp["selftext"])

    # --- text
    parts = [f"# {acq.title or ''}", f"r/{post.get('subreddit', '')} - {acq.author or ''} - created_utc {post.get('created_utc', '')}", ""]
    if selftext and selftext.strip() not in REMOVED:
        parts.append(selftext)
    if cid:
        try:
            cdata = ctx.fetcher.get(COMMENTS.format(id=cid)).json().get("data") or []
            if cdata:
                parts += ["", f"## Linked comment {cid} by u/{cdata[0].get('author')}", "", html.unescape(cdata[0].get("body") or "")]
        except (FetchError, ValueError) as e:
            acq.note(f"linked comment {cid} not retrieved: {e}")
    if removed:
        acq.note(f"post body removed (removed_by_category={post.get('removed_by_category')})")
    acq.save_text("\n".join(parts))
    acq.save_meta({k: post.get(k) for k in ("id", "permalink", "title", "author", "subreddit", "created_utc", "url",
                                             "is_video", "is_gallery", "is_self", "domain", "post_hint",
                                             "removed_by_category", "over_18")})
    declared = bool(rv or post.get("media_metadata") or post.get("is_gallery") or re.search(r"i\.redd\.it", url))
    if declared and not acq.has_content_media():
        return acq.finish(access="viewable", acquisition="failed", source_kind="original",
                          error="post declares media but none could be downloaded (deleted from CDN?)")
    return acq.finish(access="viewable", source_kind="original" if acq.has_content_media() else "text_only")
