"""Polite HTTP layer: one shared client, per-host rate limiting, bounded retries, capped
streaming downloads. No anti-bot evasion: a normal desktop browser User-Agent, no cookie
forging beyond what an adapter documents, and blocked responses are reported, not worked around.
"""
from __future__ import annotations

import hashlib
import mimetypes
import os
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional
from urllib.parse import unquote, urlsplit

import httpx

BROWSER_UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
              "Chrome/131.0.0.0 Safari/537.36")
DEFAULT_HEADERS = {"User-Agent": BROWSER_UA, "Accept-Language": "en-US,en;q=0.8,zh-CN;q=0.6,ja;q=0.5"}

MAX_FILE_BYTES = 500 * 1024 * 1024

# Minimum seconds between requests to one host. Large platforms/CDNs: 1 req/s. Everything
# else (small blogs, forums, community APIs) gets a slower default.
BIG_HOST_INTERVAL = 1.0
SMALL_HOST_INTERVAL = 2.5
BIG_HOST_SUFFIXES = (
    "youtube.com", "ytimg.com", "googlevideo.com", "twimg.com", "fxtwitter.com", "x.com", "reddit.com",
    "redd.it", "redditmedia.com", "note.com", "st-note.com", "bilibili.com", "hdslb.com", "douyin.com",
    "xiaohongshu.com", "rednote.com", "xhscdn.com", "weibo.com", "weibo.cn", "sinaimg.cn", "github.com",
    "githubusercontent.com", "linkedin.com", "licdn.com", "medium.com", "firebaseio.com", "cloudfront.net",
    "amazonaws.com", "akamaized.net", "fastly.net", "googleusercontent.com", "wp.com", "imgur.com",
    "ldstatic.com", "futurecdn.net", "substackcdn.com", "yimg.com",
)
HOST_INTERVAL_OVERRIDES = {"arctic-shift.photon-reddit.com": 2.5, "linux.do": 2.0, "api.github.com": 2.0}


def host_interval(host: str) -> float:
    host = host.lower()
    if host in HOST_INTERVAL_OVERRIDES:
        return HOST_INTERVAL_OVERRIDES[host]
    if any(host == s or host.endswith("." + s) for s in BIG_HOST_SUFFIXES):
        return BIG_HOST_INTERVAL
    return SMALL_HOST_INTERVAL


class RateLimiter:
    """Per-host minimum spacing between request *starts*; safe across threads."""

    def __init__(self, interval_fn=host_interval, clock=time.monotonic, sleep=time.sleep):
        self._interval_fn = interval_fn
        self._clock = clock
        self._sleep = sleep
        self._next: dict[str, float] = {}
        self._lock = threading.Lock()

    def wait(self, host: str) -> float:
        host = host.lower()
        with self._lock:
            now = self._clock()
            at = max(now, self._next.get(host, 0.0))
            self._next[host] = at + self._interval_fn(host)
        delay = at - now
        if delay > 0:
            self._sleep(delay)
        return max(delay, 0.0)


class FetchError(Exception):
    def __init__(self, msg: str, status: Optional[int] = None, url: str = ""):
        super().__init__(msg)
        self.status = status
        self.url = url


@dataclass
class Downloaded:
    path: Path
    sha256: str
    bytes: int
    content_type: str
    url: str


_CT_EXT = {
    "image/jpeg": ".jpg", "image/jpg": ".jpg", "image/png": ".png", "image/gif": ".gif", "image/webp": ".webp",
    "image/avif": ".avif", "image/bmp": ".bmp", "image/svg+xml": ".svg", "video/mp4": ".mp4",
    "video/webm": ".webm", "video/quicktime": ".mov", "audio/mpeg": ".mp3", "audio/mp3": ".mp3",
    "audio/wav": ".wav", "audio/x-wav": ".wav", "audio/mp4": ".m4a", "audio/x-m4a": ".m4a", "audio/aac": ".aac",
    "audio/ogg": ".ogg", "application/pdf": ".pdf", "video/x-m4v": ".m4v",
}
_KNOWN_EXT = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".avif", ".bmp", ".mp4", ".webm", ".mov", ".m4v", ".mkv",
              ".mp3", ".wav", ".m4a", ".aac", ".ogg", ".opus", ".flac", ".pdf", ".svg"}


def guess_ext(url: str, content_type: str = "") -> str:
    ct = (content_type or "").split(";")[0].strip().lower()
    if ct in _CT_EXT:
        return _CT_EXT[ct]
    ext = os.path.splitext(unquote(urlsplit(url).path))[1].lower()
    if ext in _KNOWN_EXT:
        return ".jpg" if ext == ".jpeg" else ext
    m = re.search(r"[?&]format=(jpg|jpeg|png|webp|gif)", url)
    if m:
        return "." + m.group(1).replace("jpeg", "jpg")
    return mimetypes.guess_extension(ct) or ".bin"


class Fetcher:
    def __init__(self, limiter: Optional[RateLimiter] = None, timeout: float = 30.0, max_attempts: int = 2):
        self.limiter = limiter or RateLimiter()
        self.max_attempts = max_attempts
        try:
            import h2  # noqa: F401
            http2 = True     # same protocol a browser speaks; some sites (linux.do) challenge HTTP/1.1 clients
        except ImportError:
            http2 = False
        self.client = httpx.Client(headers=DEFAULT_HEADERS, follow_redirects=True, max_redirects=8, http2=http2,
                                   timeout=httpx.Timeout(timeout, connect=15.0),
                                   limits=httpx.Limits(max_connections=32, max_keepalive_connections=16))
        # plain HTTP/1.1 client, used only when a server resets/misbehaves on HTTP/2
        self.client_h1 = httpx.Client(headers=DEFAULT_HEADERS, follow_redirects=True, max_redirects=8,
                                      timeout=httpx.Timeout(timeout, connect=15.0)) if http2 else self.client
        self.n_requests = 0
        self._lock = threading.Lock()

    def close(self):
        self.client.close()
        if self.client_h1 is not self.client:
            self.client_h1.close()

    def get(self, url: str, *, headers: Optional[dict] = None, ok=(200,), max_attempts: Optional[int] = None) -> httpx.Response:
        """GET with rate limit. Retries only transport errors / 5xx / 429 (once); 4xx is final."""
        attempts = max_attempts or self.max_attempts
        last: Optional[Exception] = None
        client = self.client
        for i in range(attempts):
            self.limiter.wait(urlsplit(url).netloc)
            with self._lock:
                self.n_requests += 1
            try:
                r = client.get(url, headers=headers)
            except httpx.RemoteProtocolError as e:
                last = FetchError(f"{type(e).__name__}: {e}"[:300], None, url)
                client = self.client_h1
                continue
            except httpx.HTTPError as e:
                last = FetchError(f"{type(e).__name__}: {e}"[:300], None, url)
                time.sleep(1.5 * (i + 1))
                continue
            if r.status_code in ok:
                return r
            last = FetchError(f"HTTP {r.status_code}", r.status_code, url)
            if r.status_code == 429 or r.status_code >= 500 or (r.status_code == 422 and "slow down" in r.text[:200].lower()):
                time.sleep(4.0 * (i + 1))
                continue
            break
        raise last  # type: ignore[misc]

    def download(self, url: str, dest_dir: Path, stem: str, *, headers: Optional[dict] = None,
                 max_bytes: int = MAX_FILE_BYTES, min_bytes: int = 0,
                 accept_types: tuple[str, ...] = ("image/", "video/", "audio/", "application/pdf",
                                                  "application/octet-stream", "binary/octet-stream")) -> Downloaded:
        """Stream ``url`` to ``dest_dir/<stem><ext>`` (ext from content-type/URL). Enforces
        size caps and rejects HTML error pages. Raises FetchError on any problem."""
        dest_dir.mkdir(parents=True, exist_ok=True)
        tmp = dest_dir / f".{stem}.part"
        last: Optional[Exception] = None
        for i in range(self.max_attempts):
            self.limiter.wait(urlsplit(url).netloc)
            with self._lock:
                self.n_requests += 1
            try:
                with self.client.stream("GET", url, headers=headers) as r:
                    if r.status_code != 200:
                        last = FetchError(f"HTTP {r.status_code}", r.status_code, url)
                        if r.status_code == 429 or r.status_code >= 500:
                            time.sleep(3.0 * (i + 1))
                            continue
                        break
                    ct = r.headers.get("content-type", "")
                    ct0 = ct.split(";")[0].strip().lower()
                    if ct0 and not any(ct0.startswith(a) for a in accept_types):
                        raise FetchError(f"unexpected content-type {ct0}", 200, url)
                    cl = r.headers.get("content-length")
                    if cl and cl.isdigit() and int(cl) > max_bytes:
                        raise FetchError(f"file too large ({cl} bytes > cap {max_bytes})", 200, url)
                    h = hashlib.sha256()
                    n = 0
                    with open(tmp, "wb") as f:
                        for chunk in r.iter_bytes(1 << 16):
                            n += len(chunk)
                            if n > max_bytes:
                                raise FetchError(f"file exceeded cap {max_bytes} bytes", 200, url)
                            h.update(chunk)
                            f.write(chunk)
                if n < max(min_bytes, 1):
                    tmp.unlink(missing_ok=True)
                    raise FetchError(f"too small ({n} bytes < {min_bytes})", 200, url)
                final = dest_dir / f"{stem}{guess_ext(str(r.url), ct)}"
                os.replace(tmp, final)
                return Downloaded(final, h.hexdigest(), n, ct0, url)
            except FetchError as e:
                tmp.unlink(missing_ok=True)
                raise e
            except (httpx.HTTPError, OSError) as e:
                tmp.unlink(missing_ok=True)
                last = FetchError(f"{type(e).__name__}: {e}"[:300], None, url)
                time.sleep(1.5 * (i + 1))
        raise last  # type: ignore[misc]
