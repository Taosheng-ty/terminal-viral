"""Xiaohongshu (RedNote), Weibo and LinkedIn: platforms where anonymous access yields at most
the page's own meta/initial-state. We read what the page gives a normal anonymous visitor and
stop at login walls."""
from __future__ import annotations

import json
import re
from typing import Any, Optional

from .base import Acq, Context
from .htmlutil import meta, soup_of
from .http import FetchError

_STATE_RE = re.compile(r"window\.__INITIAL_STATE__\s*=\s*(\{.*?\})\s*</script>", re.S)


def parse_initial_state(html: str) -> Optional[dict]:
    """Tolerant parse of XHS ``window.__INITIAL_STATE__`` (JS object literal with ``undefined``)."""
    m = _STATE_RE.search(html)
    if not m:
        return None
    raw = m.group(1)
    raw = re.sub(r"(?<=[:\[,])\s*undefined\s*(?=[,}\]])", "null", raw)
    try:
        return json.loads(raw)
    except ValueError:
        return None


def xhs_note_from_state(state: dict) -> Optional[dict]:
    ndm = ((state.get("note") or {}).get("noteDetailMap")) or {}
    for k, v in ndm.items():
        note = (v or {}).get("note") or {}
        if note.get("noteId") or note.get("title") or note.get("desc"):
            return note
    return None


def xhs_media(note: dict) -> tuple[list[str], list[str]]:
    imgs, vids = [], []
    for im in note.get("imageList") or []:
        u = im.get("urlDefault") or im.get("url") or next((x.get("url") for x in im.get("infoList") or [] if x.get("url")), None)
        if u:
            imgs.append(u.replace("http://", "https://"))
    stream = (((note.get("video") or {}).get("media") or {}).get("stream")) or {}
    for codec in ("h264", "h265", "av1"):
        for s in stream.get(codec) or []:
            u = s.get("masterUrl") or (s.get("backupUrls") or [None])[0]
            if u:
                vids.append(u.replace("http://", "https://"))
                break
        if vids:
            break
    return imgs, vids


def acquire_xiaohongshu(task, ctx: Context):
    acq = Acq(task, ctx, "xiaohongshu_page")
    try:
        r = ctx.fetcher.get(task.source_url, max_attempts=1)
    except FetchError as e:
        return acq.finish(access="blocked", acquisition="manual_required", source_kind="original",
                          error=f"xiaohongshu page: {e}")
    final = str(r.url)
    if "/login" in final:
        return acq.finish(access="login_required", acquisition="manual_required", source_kind="original",
                          error="redirected to the RedNote login page; note is only viewable when signed in")
    if "/404" in final or "error_code" in final:
        m = re.search(r"error_code=(\d+)", final)
        return acq.finish(access="unavailable", acquisition="manual_required", source_kind="original",
                          error=f"RedNote redirected to its 'note temporarily unavailable' page (error_code={m.group(1) if m else '?'}); "
                                "note deleted, region-restricted, or needs the app/share token")
    state = parse_initial_state(r.text)
    note = xhs_note_from_state(state) if state else None
    if not note:
        return acq.finish(access="blocked", acquisition="manual_required", source_kind="original",
                          error="page loaded but __INITIAL_STATE__ has no note detail (tolerant parse failed or empty)")
    acq.title = note.get("title") or acq.title
    acq.author = (note.get("user") or {}).get("nickname")
    imgs, vids = xhs_media(note)
    for i, u in enumerate(vids, 1):
        acq.add_media(u, "post_video", f"post_video_{i:02d}", headers={"Referer": "https://www.xiaohongshu.com/"})
    for i, u in enumerate(imgs, 1):
        acq.add_media(u, "post_image", f"post_image_{i:02d}", headers={"Referer": "https://www.xiaohongshu.com/"})
    acq.save_text(f"# {acq.title or ''}\n\nAuthor: {acq.author}\n\n{note.get('desc') or ''}")
    if (imgs or vids) and not acq.has_content_media():
        return acq.finish(access="viewable", acquisition="manual_required", source_kind="original",
                          error="note text parsed but media CDN downloads failed")
    return acq.finish(access="viewable", source_kind="original")


def _meta_only(task, ctx: Context, adapter: str, platform_note: str, login_markers: tuple[str, ...]):
    acq = Acq(task, ctx, adapter)
    try:
        r = ctx.fetcher.get(task.source_url, max_attempts=1)
    except FetchError as e:
        st = e.status
        access = "unavailable" if st in (404, 410) else "login_required" if st in (401, 403, 999) else "unknown"
        return acq, None, acq.finish(access=access, acquisition="manual_required" if access == "login_required" else "failed",
                                     source_kind="original", error=f"{adapter}: {e}")
    final = str(r.url)
    if any(mk in final for mk in login_markers):
        return acq, None, acq.finish(access="login_required", acquisition="manual_required", source_kind="original",
                                     error=f"redirected to a login wall ({final.split('?')[0]})")
    soup = soup_of(r.text)
    m = meta(soup)
    acq.title = m.get("og:title") or m.get("title") or acq.title
    desc = m.get("og:description") or m.get("description") or ""
    if m.get("og:image"):
        acq.add_media(m["og:image"], "og_image", "og_image", min_bytes=5120, headers={"Referer": final})
    body = f"# {acq.title or ''}\n\n{desc}\n\n({platform_note})"
    if desc or acq.title:
        acq.save_text(body)
    return acq, (soup, m, r), None


def acquire_weibo(task, ctx: Context):
    acq, got, res = _meta_only(task, ctx, "weibo_page_meta",
                               "Weibo page meta only: anonymous ajax API is 403, so the original post body and media were not retrievable.",
                               ("passport.weibo", "/login", "/signin"))
    if res is not None:
        return res
    acq.note("saved text is the public page title/summary, not the original post body")
    return acq.finish(access="login_required", acquisition="manual_required",
                      source_kind="text_only",
                      error="Weibo status media/full text need a logged-in session (ajax API 403 anonymously); "
                            "only the page title/description were saved")


def acquire_linkedin(task, ctx: Context):
    acq, got, res = _meta_only(task, ctx, "linkedin_og_meta",
                               "LinkedIn public og: meta only; post media sits behind the sign-in wall.",
                               ("/authwall", "/login", "/signup", "/checkpoint"))
    if res is not None:
        return res
    soup, m, r = got
    if m.get("og:video") or m.get("og:video:url"):
        acq.note("post declares og:video; LinkedIn video streams are behind sign-in and were not fetched")
        return acq.finish(access="viewable", acquisition="manual_required", source_kind="original",
                          error="post has a video that is only playable when signed in; og text/image saved")
    if not acq.text_path:
        return acq.finish(access="login_required", acquisition="manual_required", source_kind="original",
                          error="no public og: metadata exposed (sign-in required)")
    return acq.finish(access="viewable", acquisition="text_only_obtained", source_kind="text_only")
