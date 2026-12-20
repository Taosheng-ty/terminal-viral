"""note.com articles via the public v3 note API (title + body HTML), plus embedded images.
Embedded X posts are fetched through the X adapter; YouTube/other embeds are recorded as refs."""
from __future__ import annotations

import re

from . import x as x_adapter
from .base import Acq, Context
from .htmlutil import embedded_refs, html_to_text, image_urls, media_urls, soup_of, x_refs
from .http import FetchError

API = "https://note.com/api/v3/notes/{key}"
MAX_X_EMBEDS = 5


def note_key(url: str):
    m = re.search(r"/n/(n[0-9a-f]{8,})", url)
    return m.group(1) if m else None


def acquire(task, ctx: Context):
    acq = Acq(task, ctx, "note_api")
    key = note_key(task.canonical_url) or note_key(task.source_url)
    if not key:
        from . import generic
        return generic.acquire(task, ctx)
    try:
        data = ctx.fetcher.get(API.format(key=key)).json().get("data") or {}
    except FetchError as e:
        gone = e.status in (404, 410)
        return acq.finish(access="unavailable" if gone else "unknown", acquisition="failed", source_kind="original",
                          error=f"note API: {e}")
    except ValueError:
        return acq.finish(access="unknown", acquisition="failed", source_kind="original", error="note API: non-JSON")
    acq.title = data.get("name") or acq.title
    acq.default_headers = {"Referer": "https://note.com/"}
    user = data.get("user") or {}
    acq.author = f"{user.get('nickname', '')} ({user.get('urlname', '')})".strip() or None
    body = data.get("body") or ""
    soup = soup_of(body)
    for i, u in enumerate(image_urls(soup, "https://note.com/"), 1):
        acq.add_media(u, "article_image", f"article_image_{i:02d}", min_bytes=5120, min_side=160)
    for role, u in media_urls(soup, "https://note.com/"):
        acq.add_media(u, role)
    if data.get("eyecatch"):
        acq.add_media(data["eyecatch"], "cover", "cover")
    refs = embedded_refs(soup, "https://note.com/")
    for r in refs:
        acq.add_ref(r)
    for user_, sid in x_refs(refs)[:MAX_X_EMBEDS]:
        _, err = x_adapter.fetch_status(acq, ctx, user_, sid, prefix="embedded_post", include_text=False)
        if err:
            acq.note(f"embedded X post {sid} not fetched: {err}")
    limited = bool(data.get("is_limited")) or (data.get("price") or 0) > 0
    if limited:
        acq.note(f"paid/limited note (price={data.get('price')}); only the free preview part of the body was available")
    text = html_to_text(soup)
    acq.save_text(f"# {acq.title or ''}\n\nPublished: {data.get('publish_at', '')}\n\n{text}")
    acq.save_meta({k: data.get(k) for k in ("key", "name", "type", "publish_at", "price", "is_limited", "can_read")}
                  | {"author_urlname": user.get("urlname"), "author_nickname": user.get("nickname")})
    return acq.finish(access="viewable", source_kind="original")
