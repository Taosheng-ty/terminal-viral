"""HTML helpers shared by the article-style adapters (generic web, note.com, Discourse, ...)."""
from __future__ import annotations

import re
from typing import Iterable, Optional
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup, NavigableString, Tag

from ..ingest import bilibili_ref, x_status_ref, youtube_id

DROP_TAGS = ("script", "style", "noscript", "template", "svg", "form", "nav", "footer", "header", "aside",
             "button", "iframe", "select", "input")
BLOCK_TAGS = {"p", "div", "section", "article", "li", "ul", "ol", "blockquote", "pre", "table", "tr", "br",
              "h1", "h2", "h3", "h4", "h5", "h6", "figure", "figcaption", "hr", "dd", "dt"}
JUNK_IMG_RE = re.compile(r"(avatar|logo|icon|sprite|emoji|badge|favicon|gravatar|profile[_-]?(pic|image|photo)|"
                         r"spinner|loading|placeholder|pixel|tracking|1x1|blank\.|spacer|/ads?/|button|"
                         r"user_avatar|author|share[_-]|social)", re.I)
MEDIA_LINK_RE = re.compile(r"\.(mp4|webm|mov|m4v|mp3|wav|m4a|ogg|flac|pdf)(?:$|[?#])", re.I)
BAD_CLASS_RE = re.compile(r"(comment|sidebar|related|recommend|footer|nav|menu|share|social|newsletter|"
                          r"subscribe|promo|advert|cookie|popup|modal|breadcrumb|author-bio|byline-avatar)", re.I)


def soup_of(html: str) -> BeautifulSoup:
    try:
        return BeautifulSoup(html, "lxml")
    except Exception:
        return BeautifulSoup(html, "html.parser")


def meta(soup: BeautifulSoup) -> dict:
    """og:/twitter:/standard meta as a flat dict (first value wins)."""
    out: dict = {}
    for m in soup.find_all("meta"):
        k = m.get("property") or m.get("name") or m.get("itemprop")
        v = m.get("content")
        if k and v and k.lower() not in out:
            out[k.lower()] = v.strip()
    if soup.title and soup.title.string:
        out.setdefault("title", soup.title.string.strip())
    return out


def html_to_text(node) -> str:
    """Readable plain text / light markdown from an HTML fragment."""
    if isinstance(node, str):
        node = soup_of(node)
    out: list[str] = []

    def walk(n):
        for c in n.children:
            if isinstance(c, NavigableString):
                if type(c) is NavigableString:
                    out.append(re.sub(r"\s+", " ", str(c)))
                continue
            if not isinstance(c, Tag) or c.name in DROP_TAGS:
                continue
            name = c.name
            if name in ("h1", "h2", "h3", "h4", "h5", "h6"):
                out.append("\n\n" + "#" * int(name[1]) + " ")
                walk(c)
                out.append("\n\n")
            elif name == "br":
                out.append("\n")
            elif name == "li":
                out.append("\n- ")
                walk(c)
            elif name == "pre":
                out.append("\n\n```\n" + c.get_text() + "\n```\n\n")
            elif name == "img":
                alt = (c.get("alt") or "").strip()
                out.append(f" [image{': ' + alt if alt else ''}] ")
            elif name == "a":
                walk(c)
                href = c.get("href") or ""
                if href.startswith("http") and href not in c.get_text():
                    out.append(f" ({href})")
            elif name in BLOCK_TAGS:
                out.append("\n\n")
                walk(c)
                out.append("\n\n")
            else:
                walk(c)

    walk(node)
    text = "".join(out)
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n[ \t]+", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return re.sub(r"[ \t]{2,}", " ", text).strip()


def content_root(soup: BeautifulSoup) -> Tag:
    """Best-effort main-content container: <article>/<main>/known ids, else the densest <div>."""
    for sel in ("article", "main", "[role=main]", "#content", ".post-content", ".entry-content",
                ".article-content", ".article-body", ".post-body", ".markdown-body", ".content"):
        cands = soup.select(sel)
        if cands:
            best = max(cands, key=lambda t: len(t.get_text(" ", strip=True)))
            if len(best.get_text(" ", strip=True)) > 300:
                return best
    body = soup.body or soup
    best, score = body, 0
    for d in body.find_all(["div", "section"]):
        ps = d.find_all("p", recursive=False)
        s = sum(len(p.get_text(" ", strip=True)) for p in ps)
        if s > score:
            best, score = d, s
    return best


def prune(root: Tag) -> None:
    for t in root.find_all(DROP_TAGS[:5]):
        t.decompose()
    for t in root.find_all(True):
        if t.attrs is None:
            continue
        ident = " ".join(t.get("class") or []) + " " + (t.get("id") or "")
        if ident.strip() and BAD_CLASS_RE.search(ident) and len(t.get_text(" ", strip=True)) < 2000:
            t.decompose()


def _srcset_best(srcset: str) -> Optional[str]:
    best, best_w = None, -1.0
    for part in re.split(r",\s+", srcset.strip()):     # URLs may themselves contain commas (substack/cloudinary)
        bits = part.strip().rstrip(",").split()
        if not bits:
            continue
        w = 0.0
        if len(bits) > 1:
            m = re.match(r"([\d.]+)[wx]", bits[1])
            w = float(m.group(1)) if m else 0.0
        if w > best_w:
            best, best_w = bits[0], w
    return best


def image_urls(root: Tag, base: str) -> list[str]:
    """In-content image URLs in document order (largest srcset candidate; lazy-load attrs)."""
    urls: list[str] = []
    for img in root.find_all("img"):
        cand = None
        for attr in ("data-original", "data-src", "data-lazy-src", "data-full-url", "data-orig-file", "src"):
            v = img.get(attr)
            if v and not v.startswith("data:"):
                cand = v
                break
        ss = img.get("srcset") or img.get("data-srcset")
        if ss:
            cand = _srcset_best(ss) or cand
        par = img.find_parent("a")
        if par is not None and re.search(r"\.(jpe?g|png|webp|gif)(?:$|\?)", par.get("href") or "", re.I):
            cand = par.get("href")       # lightbox link to the full-size original
        if not cand:
            continue
        try:
            w, h = int(img.get("width") or 0), int(img.get("height") or 0)
        except ValueError:
            w = h = 0
        if (w and w < 120) or (h and h < 120):
            continue
        ident = " ".join(img.get("class") or []) + " " + cand
        if JUNK_IMG_RE.search(ident) or cand.lower().split("?")[0].endswith(".svg"):
            continue
        u = urljoin(base, cand)
        if u.startswith("http") and u not in urls:
            urls.append(u)
    return urls


def media_urls(root: Tag, base: str) -> list[tuple[str, str]]:
    """Directly linked video/audio/pdf files: (<role>, url). Covers <video>/<audio>/<source> and <a href>."""
    out: list[tuple[str, str]] = []

    def push(role, u):
        u = urljoin(base, u)
        if u.startswith("http") and not u.startswith("blob:") and (role, u) not in out and ".m3u8" not in u:
            out.append((role, u))

    for tag in root.find_all(["video", "audio"]):
        kind = "article_video" if tag.name == "video" else "article_audio"
        if tag.get("src"):
            push(kind, tag["src"])
        for s in tag.find_all("source"):
            if s.get("src"):
                push(kind, s["src"])
                break
    for a in root.find_all("a", href=True):
        m = MEDIA_LINK_RE.search(a["href"])
        if m:
            ext = m.group(1).lower()
            role = "linked_document" if ext == "pdf" else "linked_audio" if ext in ("mp3", "wav", "m4a", "ogg", "flac") else "linked_video"
            push(role, a["href"])
    return out


def embedded_refs(soup_or_tag, base: str = "") -> list[str]:
    """URLs of embedded/linked third-party posts: YouTube, X, Bilibili (iframes, blockquotes, links)."""
    refs: list[str] = []

    def push(u):
        if u and u not in refs:
            refs.append(u)

    for t in soup_or_tag.find_all(["iframe", "embed"]):
        src = t.get("src") or t.get("data-src") or ""
        if not src:
            continue
        src = urljoin(base or "https://x/", src)
        vid = youtube_id(src)
        if vid:
            push(f"https://www.youtube.com/watch?v={vid}")
        elif "player.bilibili.com" in src:
            m = re.search(r"bvid=(BV\w{10})", src)
            push(f"https://www.bilibili.com/video/{m.group(1)}" if m else src)
        elif "platform.twitter.com" in src or "vimeo.com" in src or "loom.com" in src:
            push(src)
    for t in soup_or_tag.find_all(attrs={"data-src": True}):
        u = t.get("data-src") or ""
        vid = youtube_id(u)
        if vid:
            push(f"https://www.youtube.com/watch?v={vid}")
        elif x_status_ref(u):
            a, b = x_status_ref(u)
            push(f"https://x.com/{a}/status/{b}")
    for a in soup_or_tag.find_all("a", href=True):
        h = a["href"]
        xr = x_status_ref(h)
        if xr and urlsplit(h).netloc.lower().replace("www.", "") in ("x.com", "twitter.com"):
            push(f"https://x.com/{xr[0]}/status/{xr[1]}")
            continue
        vid = youtube_id(h)
        if vid:
            push(f"https://www.youtube.com/watch?v={vid}")
            continue
        bv = bilibili_ref(h)
        if bv:
            push(f"https://www.bilibili.com/video/{bv}")
    return refs


def x_refs(refs: Iterable[str]) -> list[tuple[str, str]]:
    out = []
    for r in refs:
        xr = x_status_ref(r)
        if xr and xr not in out:
            out.append(xr)
    return out
