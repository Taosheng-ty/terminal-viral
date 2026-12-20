"""GitHub repository pages. Markdown comes from raw.githubusercontent.com (README for a repo
root, the file itself for /blob/ URLs); images referenced by the markdown are downloaded."""
from __future__ import annotations

import re
from typing import Optional
from urllib.parse import urljoin, urlsplit

from .base import Acq, Context
from .http import FetchError

RAW = "https://raw.githubusercontent.com"
README_NAMES = ("README.md", "readme.md", "README.MD", "Readme.md", "README.rst", "README")
MD_IMG_RE = re.compile(r"!\[[^\]]*\]\(\s*<?([^)\s>]+)>?(?:\s+\"[^\"]*\")?\s*\)")
HTML_IMG_RE = re.compile(r"<img[^>]+src=[\"']([^\"']+)[\"']", re.I)
HTML_VIDEO_RE = re.compile(r"<(?:video|source)[^>]+src=[\"']([^\"']+)[\"']", re.I)
ASSET_VIDEO_RE = re.compile(r"https://(?:github\.com/user-attachments/assets/[0-9a-f-]+|user-images\.githubusercontent\.com/\S+?\.(?:mp4|mov|webm))")
LINK_MEDIA_RE = re.compile(r"\]\(\s*<?([^)\s>]+\.(?:mp4|mov|webm|mp3|wav|m4a|pdf))>?\s*\)", re.I)
BADGE_RE = re.compile(r"(shields\.io|badge|badgen\.net|img\.shields|star-history|contrib\.rocks|"
                      r"github-readme-stats|komarev|visitor|hits\.|/workflows/|avatars\.githubusercontent)", re.I)


def parse(url: str) -> Optional[dict]:
    parts = [p for p in urlsplit(url).path.split("/") if p]
    if len(parts) < 2:
        return None
    d = {"owner": parts[0], "repo": parts[1], "kind": "repo", "ref": "HEAD", "path": ""}
    if len(parts) >= 4 and parts[2] in ("blob", "tree", "raw"):
        d.update(kind=parts[2], ref=parts[3], path="/".join(parts[4:]))
    elif len(parts) > 2:
        d["kind"] = "other"
    return d


def md_media(md: str, raw_base: str, blob_base: str) -> tuple[list[str], list[str]]:
    """(image urls, video/audio/pdf urls) referenced by a markdown document, made absolute."""
    def absu(u: str) -> str:
        u = u.strip()
        if u.startswith("//"):
            return "https:" + u
        if u.startswith("http"):
            m = re.match(r"https://github\.com/([^/]+)/([^/]+)/(?:blob|raw)/(.+)", u)
            return f"{RAW}/{m.group(1)}/{m.group(2)}/{m.group(3).split('?')[0]}" if m else u
        return urljoin(raw_base, u.split("?")[0])
    imgs, vids = [], []
    for u in MD_IMG_RE.findall(md) + HTML_IMG_RE.findall(md):
        if BADGE_RE.search(u) or u.lower().split("?")[0].endswith(".svg") or u.startswith("data:"):
            continue
        a = absu(u)
        if a not in imgs:
            imgs.append(a)
    for u in HTML_VIDEO_RE.findall(md) + LINK_MEDIA_RE.findall(md) + ASSET_VIDEO_RE.findall(md):
        a = absu(u)
        if a not in vids and a not in imgs:
            vids.append(a)
    return imgs, vids


def acquire(task, ctx: Context):
    acq = Acq(task, ctx, "github_raw")
    info = parse(task.canonical_url)
    if not info or info["kind"] == "other":
        from . import generic
        return generic.acquire(task, ctx)
    o, r, ref, path = info["owner"], info["repo"], info["ref"], info["path"]
    cands = []
    if info["kind"] == "repo" or (info["kind"] == "tree"):
        prefix = (path.rstrip("/") + "/") if path else ""
        cands = [f"{RAW}/{o}/{r}/{ref}/{prefix}{n}" for n in README_NAMES]
    else:
        cands = [f"{RAW}/{o}/{r}/{ref}/{path}"]
    md, used, last = None, None, None
    for c in cands:
        try:
            resp = ctx.fetcher.get(c, max_attempts=1)
            md, used = resp.text, c
            break
        except FetchError as e:
            last = e
            if e.status != 404:
                break
    if md is None:
        gone = last is not None and last.status == 404
        return acq.finish(access="unavailable" if gone else "unknown", acquisition="failed", source_kind="secondary",
                          error=f"raw.githubusercontent: {last}" + (" (repo/file missing, renamed or private)" if gone else ""))
    acq.author = o
    acq.title = acq.title or f"{o}/{r}" + (f": {path}" if path else "")
    acq.save_text(md, name="text.md")
    imgs, vids = md_media(md, used, f"https://github.com/{o}/{r}/blob/{ref}/")
    for i, u in enumerate(imgs, 1):
        acq.add_media(u, "article_image", f"article_image_{i:02d}", min_bytes=5120, min_side=160)
    for i, u in enumerate(vids, 1):
        role = "linked_document" if u.lower().endswith(".pdf") else "linked_audio" if u.lower().endswith((".mp3", ".wav", ".m4a")) else "article_video"
        acq.add_media(u, role)
    from .htmlutil import embedded_refs, soup_of
    for m in re.findall(r"https?://[^\s)\]\"'<>]+", md):
        if any(h in m for h in ("x.com/", "twitter.com/", "youtube.com/watch", "youtu.be/", "bilibili.com/video/")):
            from ..ingest import canonicalize_url
            acq.add_ref(canonicalize_url(m.rstrip(".,;")))
    n_refs = len(acq.embedded_refs)
    if n_refs:
        acq.note(f"curated list: {n_refs} outbound post links found (first 40 kept in embedded_refs; not fetched)")
    return acq.finish(access="viewable", source_kind="secondary")
