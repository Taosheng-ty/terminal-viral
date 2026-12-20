"""Generic article adapter for "other web" sources (news sites, blogs, forums, mirrors).

One GET of the page with a normal browser User-Agent. Saves cleaned article text, og: metadata,
in-article images and directly linked video/audio/pdf files; records embedded YouTube / X /
Bilibili posts as ``embedded_refs`` and fetches embedded X posts through the X adapter.
A direct media URL (pdf/mp4/image) is simply downloaded. Challenge / login pages are reported
as blocked, never worked around."""
from __future__ import annotations

import re
from urllib.parse import urlsplit

from . import x as x_adapter
from .base import Acq, Context
from .htmlutil import (MEDIA_LINK_RE, content_root, embedded_refs, html_to_text, image_urls, media_urls, meta,
                       prune, soup_of, x_refs)
from .http import FetchError

MAX_X_EMBEDS = 5
CHALLENGE_MARKERS = ("just a moment...", "attention required! | cloudflare", "checking your browser",
                     "verify you are human", "enable javascript and cookies to continue", "access denied",
                     "captcha", "are you a robot", "security check", "pardon our interruption",
                     "request unsuccessful. incapsula", "百度安全验证", "安全验证", "访问验证")
LOGIN_MARKERS = ("/login", "/signin", "/sign-in", "/authwall", "passport.", "/account/login")
NEWS_HOSTS = ("techradar.com", "tomsguide.com", "yahoo.com", "theverge.com", "36kr.com", "pcworld.com", "beebom.com",
              "smzdm.com", "ascii.jp", "woshipm.com", "yicai.com", "sina.com.cn", "sohu.com", "163.com", "qq.com",
              "ithome.com", "zdnet.com", "cnet.com", "wired.com", "arstechnica.com", "engadget.com", "mashable.com",
              "businessinsider.com", "forbes.com", "venturebeat.com", "techcrunch.com", "threadreaderapp.com",
              "zolotube.com", "24vids.com", "me.news", "nabulines.com")
FIRST_PERSON_HOSTS = ("medium.com", "dev.to", "qiita.com", "zenn.dev", "substack.com", "github.io", "hatenablog.com",
                      "v2ex.com", "wordpress.com", "blogspot.com")


def guess_source_kind(host: str) -> str:
    host = host.lower()
    if any(host == h or host.endswith("." + h) for h in NEWS_HOSTS):
        return "secondary"
    if any(host == h or host.endswith("." + h) for h in FIRST_PERSON_HOSTS):
        return "original"
    return "unknown"


def looks_like_challenge(status: int, title: str, text_len: int, html: str) -> bool:
    t = (title or "").lower()
    if any(m in t for m in CHALLENGE_MARKERS):
        return True
    head = html[:6000].lower()
    return text_len < 400 and any(m in head for m in ("cf-chl", "challenge-platform", "captcha", "_incapsula_", "px-captcha", "datadome"))


_REFRESH_RE = re.compile(r"""http-equiv=["']?refresh["']?[^>]*content=["']?\s*\d+\s*;\s*url=([^"'>\s]+)""", re.I)


def meta_refresh_target(html: str):
    m = _REFRESH_RE.search(html or "")
    return m.group(1) if m and m.group(1).startswith("http") else None


def acquire(task, ctx: Context, adapter: str = "generic_html", _hop: int = 0):
    acq = Acq(task, ctx, adapter)
    url = task.source_url
    host = urlsplit(task.canonical_url).netloc
    kind = guess_source_kind(host)

    if MEDIA_LINK_RE.search(urlsplit(url).path) or re.search(r"\.(jpe?g|png|webp|gif)$", urlsplit(url).path, re.I):
        role = "linked_document" if url.lower().split("?")[0].endswith(".pdf") else "linked_video"
        mf = acq.add_media(url, role if not re.search(r"\.(jpe?g|png|webp|gif)$", urlsplit(url).path, re.I) else "post_image")
        if mf:
            return acq.finish(access="viewable", source_kind=kind)
        return acq.finish(access="unknown", acquisition="failed", source_kind=kind,
                          error="direct media URL download failed: " + "; ".join(acq.media_errors))

    try:
        r = ctx.fetcher.get(url, headers={"Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"})
    except FetchError as e:
        st = e.status
        if st in (404, 410):
            return acq.finish(access="unavailable", acquisition="failed", source_kind=kind, error=f"page fetch: {e}")
        if st in (401, 402, 403, 406, 429, 451, 999, 503):
            return acq.finish(access="blocked", acquisition="manual_required", source_kind=kind,
                              error=f"page fetch: {e} (site refuses this client/IP; not bypassed)")
        return acq.finish(access="unknown", acquisition="failed", source_kind=kind, error=f"page fetch: {e}")
    final = str(r.url)
    ct = r.headers.get("content-type", "").lower()
    if "pdf" in ct or ct.startswith(("video/", "audio/", "image/")):
        mf = acq.add_media(final, "linked_document" if "pdf" in ct else "linked_video")
        return acq.finish(access="viewable", source_kind=kind) if mf else acq.finish(
            access="viewable", acquisition="failed", source_kind=kind, error="; ".join(acq.media_errors))
    if urlsplit(final).netloc != urlsplit(url).netloc and any(m in final.lower() for m in LOGIN_MARKERS):
        return acq.finish(access="login_required", acquisition="manual_required", source_kind=kind,
                          error=f"redirected to login: {final.split('?')[0]}")
    html = r.text
    soup = soup_of(html)
    m = meta(soup)
    title = m.get("og:title") or m.get("twitter:title") or m.get("title") or ""
    hop = meta_refresh_target(html) if len(html) < 4000 else None
    if hop and _hop < 1:
        # link shortener (t.co etc.) that redirects via <meta refresh>/JS: follow one hop through the router
        import dataclasses
        from ..ingest import canonicalize_url, detect_platform
        from .router import adapter_for
        t2 = dataclasses.replace(task, source_url=hop, canonical_url=canonicalize_url(hop), platform=detect_platform(hop),
                                 original_url=canonicalize_url(hop))
        fn = adapter_for(t2.platform)
        row = fn(t2, ctx, _hop=1) if fn is acquire else fn(t2, ctx)
        return row.model_copy(update={"source_url": task.source_url, "canonical_url": task.canonical_url,
                                      "platform": task.platform,
                                      "notes": (f"short link resolves to {hop} (fetched via {row.adapter})" + (" | " + row.notes if row.notes else ""))})
    root = content_root(soup)
    refs = embedded_refs(root, final)     # content area only, and before pruning (prune() drops iframes)
    imgs_before = image_urls(root, final)
    medias = media_urls(root, final)
    for k in ("og:video", "og:video:url", "og:video:secure_url", "og:audio", "twitter:player:stream"):
        v = m.get(k)
        if v and re.search(r"\.(mp4|webm|mov|mp3|m4a|wav)(?:$|\?)", v, re.I):
            role = "article_audio" if re.search(r"\.(mp3|m4a|wav)", v, re.I) else "article_video"
            if (role, v) not in medias:
                medias.append((role, v))
    prune(root)
    imgs = [u for u in image_urls(root, final)] or imgs_before[:5]
    text = html_to_text(root)
    if looks_like_challenge(r.status_code, title, len(text), html):
        return acq.finish(access="blocked", acquisition="manual_required", source_kind=kind,
                          error="anti-bot / CAPTCHA challenge page returned instead of content (not bypassed)")
    if title:
        acq.title = title
    acq.author = m.get("author") or m.get("article:author") or m.get("og:site_name") or None
    desc = m.get("og:description") or m.get("description") or ""
    js_shell = len(text) < 200
    if js_shell and not desc:
        return acq.finish(access="viewable", acquisition="no_media", source_kind=kind,
                          error="page returned no extractable article text (JavaScript-rendered shell or empty page)")
    header = f"# {acq.title or ''}\n\n" + (f"> {desc}\n\n" if desc else "")
    acq.save_text(header + text)
    if js_shell:
        acq.note("body text is JS-rendered; only meta description captured")

    for i, u in enumerate(imgs, 1):
        acq.add_media(u, "article_image", f"article_image_{i:02d}", min_bytes=5120, min_side=200,
                      headers={"Referer": final})
    for role, u in medias:
        acq.add_media(u, role, headers={"Referer": final})
    og = m.get("og:image") or m.get("twitter:image")
    if og and not any(f.origin_url == og for f in acq.files):
        from urllib.parse import urljoin
        acq.add_media(urljoin(final, og), "og_image", "og_image", min_bytes=5120, headers={"Referer": final})
    for ref in refs:
        acq.add_ref(ref)
    for user, sid in x_refs(refs)[:MAX_X_EMBEDS]:
        _, err = x_adapter.fetch_status(acq, ctx, user, sid, prefix="embedded_post", include_text=False)
        if err:
            acq.note(f"embedded X post {sid} not fetched: {err}")
    if any("youtube.com" in r_ or "bilibili.com" in r_ for r_ in refs):
        acq.note("page embeds/links YouTube or Bilibili video(s): see embedded_refs (not downloadable anonymously here)")
    return acq.finish(access="viewable", source_kind=kind)
