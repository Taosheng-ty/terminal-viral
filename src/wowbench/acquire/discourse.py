"""Discourse topics (linux.do) through the standard ``<topic>.json`` endpoint. Only the opening
post (or the specific post number in the URL) is saved - not the reply thread."""
from __future__ import annotations

import re

from .base import Acq, Context
from .htmlutil import embedded_refs, html_to_text, image_urls, media_urls, soup_of
from .http import FetchError


def topic_ref(url: str):
    m = re.search(r"/t/[^/]+/(\d+)(?:/(\d+))?", url)
    return (m.group(1), int(m.group(2)) if m.group(2) else 1) if m else None


def acquire(task, ctx: Context):
    acq = Acq(task, ctx, "discourse_json")
    ref = topic_ref(task.canonical_url)
    if not ref:
        from . import generic
        return generic.acquire(task, ctx)
    tid, post_no = ref
    base = "https://linux.do"
    try:
        r = ctx.fetcher.get(f"{base}/t/topic/{tid}" + (f"/{post_no}" if post_no > 1 else "") + ".json",
                            headers={"Accept": "application/json"})
        data = r.json()
    except FetchError as e:
        st = e.status
        access = "unavailable" if st in (404, 410) else "login_required" if st in (401, 403) else "blocked" if st == 429 else "unknown"
        return acq.finish(access=access, acquisition="manual_required" if st in (401, 403, 429) else "failed",
                          source_kind="original", error=f"discourse topic json: {e}")
    except ValueError:
        return acq.finish(access="blocked", acquisition="manual_required", source_kind="original",
                          error="discourse topic json: non-JSON response (challenge page?)")
    posts = ((data.get("post_stream") or {}).get("posts")) or []
    post = next((p for p in posts if p.get("post_number") == post_no), posts[0] if posts else None)
    acq.title = data.get("title") or acq.title
    if not post:
        return acq.finish(access="viewable", acquisition="no_media", source_kind="original", error="topic has no posts")
    acq.author = post.get("username")
    acq.default_headers = {"Referer": base + "/"}
    soup = soup_of(post.get("cooked") or "")
    for i, u in enumerate(image_urls(soup, base), 1):
        acq.add_media(u, "article_image", f"article_image_{i:02d}", min_bytes=5120, min_side=160)
    for role, u in media_urls(soup, base):
        acq.add_media(u, role)
    for ref_ in embedded_refs(soup, base):
        acq.add_ref(ref_)
    acq.save_text(f"# {acq.title or ''}\n\nPost #{post.get('post_number')} by {acq.author} at {post.get('created_at')}\n\n{html_to_text(soup)}")
    acq.save_meta({"topic_id": tid, "post_number": post.get("post_number"), "created_at": post.get("created_at"),
                   "username": post.get("username"), "posts_count": data.get("posts_count")})
    acq.note("only the referenced post was saved; replies were not collected")
    return acq.finish(access="viewable", source_kind="original")
