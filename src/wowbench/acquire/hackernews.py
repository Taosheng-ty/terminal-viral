"""Hacker News items through the official Firebase API. Saves the single item (story or comment)."""
from __future__ import annotations

from urllib.parse import parse_qsl, urlsplit

from .base import Acq, Context
from .htmlutil import html_to_text
from .http import FetchError

API = "https://hacker-news.firebaseio.com/v0/item/{id}.json"


def acquire(task, ctx: Context):
    acq = Acq(task, ctx, "hn_firebase")
    iid = dict(parse_qsl(urlsplit(task.canonical_url).query)).get("id")
    if not iid:
        return acq.finish(access="unknown", acquisition="failed", error="no HN item id in URL")
    try:
        item = ctx.fetcher.get(API.format(id=iid)).json()
    except (FetchError, ValueError) as e:
        return acq.finish(access="unknown", acquisition="failed", source_kind="text_only", error=f"HN API: {e}")
    if not item or item.get("deleted") or item.get("dead"):
        return acq.finish(access="unavailable", acquisition="failed", source_kind="text_only",
                          error="HN item missing, deleted or dead")
    acq.author = item.get("by")
    acq.title = item.get("title") or acq.title
    parts = [f"# {item.get('title') or 'HN ' + str(item.get('type'))} ({iid})",
             f"type={item.get('type')} by={item.get('by')} time={item.get('time')}"]
    if item.get("url"):
        parts.append(f"Linked URL: {item['url']}")
        acq.add_ref(item["url"])
        acq.note("story links to an external URL (recorded in embedded_refs, not fetched)")
    if item.get("text"):
        parts += ["", html_to_text(item["text"])]
    acq.save_text("\n".join(parts))
    acq.save_meta({k: item.get(k) for k in ("id", "type", "by", "time", "title", "url", "parent")})
    return acq.finish(access="viewable", source_kind="text_only")
