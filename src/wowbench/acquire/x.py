"""X / Twitter posts (and third-party mirrors of them) via the public fxtwitter JSON API,
which returns the post text and direct media URLs (pbs.twimg.com / video.twimg.com).
Mirror URLs (nitter/xitter/teapaw/sotwe/...) are never fetched: we extract <user>/<status id>
and go to the original. Profile/timeline URLs are skipped (out of scope)."""
from __future__ import annotations

import re
from typing import Optional

from ..ingest import x_status_ref
from .base import Acq, Context
from .http import FetchError

API = "https://api.fxtwitter.com/{user}/status/{sid}"


def best_video_url(m: dict) -> Optional[str]:
    """Highest-bitrate progressive mp4 among fxtwitter's variants/formats, else its default url."""
    best, best_br = None, -1
    for v in (m.get("variants") or []) + (m.get("formats") or []):
        u = v.get("url") or ""
        ct = v.get("content_type") or v.get("container") or ""
        if ".m3u8" in u or "mpegURL" in ct or "m3u8" in ct:
            continue
        br = v.get("bitrate") or 0
        if u and br > best_br:
            best, best_br = u, br
    return best or m.get("url")


def media_items(tweet: dict) -> list[dict]:
    return ((tweet.get("media") or {}).get("all")) or []


def article_text(article: dict) -> str:
    parts = [f"# {article.get('title', '').strip()}"] if article.get("title") else []
    blocks = ((article.get("content") or {}).get("blocks")) or []
    for b in blocks:
        t = (b.get("text") or "").strip()
        if t:
            parts.append(("## " + t) if str(b.get("type", "")).startswith("header") else t)
    if not blocks and article.get("preview_text"):
        parts.append(article["preview_text"])
    return "\n\n".join(parts)


def article_image_urls(article: dict) -> list[str]:
    urls = []
    cover = (((article.get("cover_media") or {}).get("media_info")) or {}).get("original_img_url")
    if cover:
        urls.append(cover)
    for me in article.get("media_entities") or []:
        u = ((me.get("media_info") or {}).get("original_img_url"))
        if u and u not in urls:
            urls.append(u)
    return urls


def fetch_status(acq: Acq, ctx: Context, user: str, sid: str, *, prefix: str = "post",
                 include_text: bool = True) -> tuple[Optional[dict], Optional[FetchError]]:
    """Fetch one status into ``acq``. ``prefix`` is 'post' for the source itself or 'embedded_post'
    when the status is an embed inside another article. Returns (tweet json | None, error | None)."""
    try:
        r = ctx.fetcher.get(API.format(user=user, sid=sid))
        tweet = (r.json() or {}).get("tweet")
    except FetchError as e:
        return None, e
    except ValueError:
        return None, FetchError("fxtwitter returned non-JSON")
    if not tweet:
        return None, FetchError("fxtwitter returned no tweet", 404)

    for i, m in enumerate(media_items(tweet), 1):
        if m.get("type") in ("video", "gif"):
            acq.add_media(best_video_url(m), f"{prefix}_video", f"{prefix}_{sid}_video_{i:02d}")
        elif m.get("type") == "photo":
            acq.add_media((m.get("url") or "") + ("?name=orig" if "?" not in (m.get("url") or "") else ""),
                          f"{prefix}_image", f"{prefix}_{sid}_image_{i:02d}")
    q = tweet.get("quote") or {}
    if prefix == "post":
        for i, m in enumerate(media_items(q), 1):
            if m.get("type") in ("video", "gif"):
                acq.add_media(best_video_url(m), "quoted_post_video", f"quoted_{q.get('id')}_video_{i:02d}")
            elif m.get("type") == "photo":
                acq.add_media(m.get("url"), "quoted_post_image", f"quoted_{q.get('id')}_image_{i:02d}")
    art = tweet.get("article") or {}
    if art and prefix == "post":
        for i, u in enumerate(article_image_urls(art), 1):
            acq.add_media(u, "article_image", f"article_image_{i:02d}", min_bytes=5120)
    for f in ((tweet.get("raw_text") or {}).get("facets")) or []:
        u = f.get("replacement") or f.get("original") or ""
        if f.get("type") == "url" and u.startswith("http"):
            acq.add_ref(u)
    if include_text:
        author = tweet.get("author") or {}
        acq.author = f"{author.get('name', '')} (@{author.get('screen_name', user)})".strip()
        acq.original_url = tweet.get("url") or acq.original_url
        text = tweet.get("text") or ""
        acq.title = (text.strip().splitlines() or [acq.title or ""])[0][:200] or acq.title
        parts = [text, f"\nPosted: {tweet.get('created_at', '')}"]
        if tweet.get("replying_to_status"):
            parts.append(f"In reply to: https://x.com/{tweet.get('replying_to')}/status/{tweet['replying_to_status']}")
            acq.note(f"post is a reply to status {tweet['replying_to_status']} (parent not fetched)")
        if q:
            qa = (q.get("author") or {}).get("screen_name", "")
            parts.append(f"\n## Quoted post ({q.get('url', '')}) by @{qa}\n\n{q.get('text', '')}")
        if art:
            parts.append("\n## X article\n\n" + article_text(art))
        acq.save_text("\n".join(parts))
        acq.save_meta({"url": tweet.get("url"), "id": tweet.get("id"), "created_at": tweet.get("created_at"),
                       "author_screen_name": author.get("screen_name"), "author_name": author.get("name"),
                       "lang": tweet.get("lang"), "replying_to_status": tweet.get("replying_to_status"),
                       "quote_url": q.get("url"),
                       "media": [{"type": m.get("type"), "url": m.get("url"), "duration": m.get("duration"),
                                  "width": m.get("width"), "height": m.get("height")} for m in media_items(tweet)],
                       "quote_media": [{"type": m.get("type"), "url": m.get("url")} for m in media_items(q)]})
    return tweet, None


def acquire(task, ctx: Context):
    acq = Acq(task, ctx, "x_fxtwitter")
    ref = x_status_ref(task.canonical_url) or x_status_ref(task.source_url)
    if not ref:
        acq.note("URL is an X profile/timeline page (via mirror), not a post; profiles and timelines are "
                 "out of scope for acquisition - skipped without a request")
        return acq.finish(access="unknown", acquisition="not_attempted", source_kind="mirror" if task.is_mirror_url else "unknown",
                          error="skipped: not a post URL (profile/timeline lead)")
    user, sid = ref
    tweet, err = fetch_status(acq, ctx, user, sid)
    if err is not None:
        gone = err.status in (401, 404, 410)
        return acq.finish(access="unavailable" if gone else "unknown", acquisition="failed",
                          source_kind="mirror" if task.is_mirror_url else "original",
                          error=f"fxtwitter: {err}" + (" (post deleted, protected or id invalid)" if gone else ""))
    has_declared_media = bool(media_items(tweet) or media_items(tweet.get("quote") or {}))
    if has_declared_media and not acq.has_content_media():
        return acq.finish(access="viewable", acquisition="failed", source_kind="original",
                          error="post has media but every media download failed")
    return acq.finish(access="viewable", source_kind="original" if acq.has_content_media() else "text_only")
