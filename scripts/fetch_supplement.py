"""Fetch public supplement media (raw input clips named in data/task_review.jsonl) into a scratch
dir. Public direct links only: no cookies, no login, no anti-bot workarounds. Sequential per host
(>=1 s spacing), stops using a host after a 403/429. Appends one JSON row per attempted URL to
the stage log. Registration is done separately by scripts/ingest_supplement.py.

Usage: python scripts/fetch_supplement.py x TARGETS.json LOG.jsonl
       python scripts/fetch_supplement.py urls TARGETS.json LOG.jsonl
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

import httpx

SCRATCH = Path("/tmp/wb_fetch")
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
MAX_BYTES = 500 * 1024 * 1024
MEDIA_EXT = {".mp4", ".mov", ".webm", ".gif", ".jpg", ".jpeg", ".png", ".webp", ".wav", ".mp3", ".m4a"}
CT_EXT = {"video/mp4": ".mp4", "video/webm": ".webm", "video/quicktime": ".mov", "image/jpeg": ".jpg",
          "image/png": ".png", "image/gif": ".gif", "image/webp": ".webp", "audio/mpeg": ".mp3",
          "audio/wav": ".wav", "audio/mp4": ".m4a", "application/zip": ".zip", "text/html": ".html"}


class Net:
    def __init__(self):
        self.client = httpx.Client(http2=True, follow_redirects=True, timeout=httpx.Timeout(30, read=120),
                                   headers={"User-Agent": UA, "Accept-Language": "en-US,en;q=0.8"})
        self.last: dict[str, float] = {}
        self.blocked: dict[str, int] = {}

    def _wait(self, host: str, gap: float):
        d = self.last.get(host, 0) + gap - time.monotonic()
        if d > 0:
            time.sleep(d)
        self.last[host] = time.monotonic()

    def host(self, url: str) -> str:
        return urlsplit(url).hostname or ""

    def get(self, url: str, gap: float = 1.5, **kw) -> httpx.Response | None:
        h = self.host(url)
        if h in self.blocked:
            return None
        self._wait(h, gap)
        r = self.client.get(url, **kw)
        if r.status_code in (403, 429):
            self.blocked[h] = r.status_code
        return r

    def download(self, url: str, dest_noext: Path, gap: float = 1.0, headers: dict | None = None) -> dict:
        """Stream url to dest (extension from content-type/URL). Returns a result dict."""
        h = self.host(url)
        if h in self.blocked:
            return {"status": "blocked", "http_status": self.blocked[h], "note": f"host {h} stopped after {self.blocked[h]}"}
        self._wait(h, gap)
        try:
            with self.client.stream("GET", url, headers=headers or {}) as r:
                if r.status_code in (403, 429):
                    self.blocked[h] = r.status_code
                    return {"status": "blocked", "http_status": r.status_code, "note": "host refused; not retried"}
                if r.status_code == 404 or r.status_code == 410:
                    return {"status": "not_found", "http_status": r.status_code}
                if r.status_code != 200:
                    return {"status": "not_found", "http_status": r.status_code, "note": "unexpected HTTP status"}
                ct = (r.headers.get("content-type") or "").split(";")[0].strip().lower()
                ext = Path(urlsplit(url).path).suffix.lower()
                if ext not in MEDIA_EXT | {".zip", ".html"}:
                    ext = CT_EXT.get(ct, ext or ".bin")
                dest = dest_noext.with_name(dest_noext.name + ext)
                dest.parent.mkdir(parents=True, exist_ok=True)
                n = 0
                with open(dest, "wb") as f:
                    for chunk in r.iter_bytes(1 << 16):
                        n += len(chunk)
                        if n > MAX_BYTES:
                            f.close(); dest.unlink()
                            return {"status": "skipped", "http_status": 200, "note": "over 500 MB cap"}
                        f.write(chunk)
                return {"status": "fetched", "http_status": 200, "local_path": str(dest), "bytes": n,
                        "content_type": ct, "final_url": str(r.url)}
        except httpx.HTTPError as e:
            return {"status": "not_found", "http_status": None, "note": f"network error: {type(e).__name__}: {e}"[:200]}


def probe(path: str) -> dict:
    """Media type / duration / size via PyAV or Pillow (reads only; never executes)."""
    p = Path(path)
    ext = p.suffix.lower()
    try:
        if ext in {".jpg", ".jpeg", ".png", ".webp", ".gif"}:
            from PIL import Image
            with Image.open(p) as im:
                return {"media_type": "image", "width": im.width, "height": im.height}
        if ext in {".mp4", ".mov", ".webm", ".wav", ".mp3", ".m4a"}:
            import av
            with av.open(str(p)) as c:
                v = next((s for s in c.streams if s.type == "video"), None)
                a = next((s for s in c.streams if s.type == "audio"), None)
                d = {"media_type": "video" if v else "audio",
                     "duration_s": round(float(c.duration) / 1e6, 2) if c.duration else None, "has_audio": bool(a)}
                if v:
                    d.update(width=v.codec_context.width, height=v.codec_context.height,
                             fps=round(float(v.average_rate), 2) if v.average_rate else None)
                return d
    except Exception as e:  # corrupt or unsupported file: report, do not fail the batch
        return {"media_type": "unreadable", "probe_error": str(e)[:120]}
    return {"media_type": ext.lstrip(".")}


def best_video_url(m: dict) -> str | None:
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


def log(fh, **row):
    fh.write(json.dumps(row, ensure_ascii=False) + "\n"); fh.flush()


def run_x(targets: list[dict], fh):
    net = Net()
    jdir = SCRATCH / "_x_json"; jdir.mkdir(parents=True, exist_ok=True)
    for t in targets:
        sid, src = t["status_id"], t["attach_to"]
        base = dict(source_id=src, idea="|".join(t["ideas"]), named_by=t["named_by"], status_id=sid)
        post_url = f"https://x.com/{t.get('user') or 'i'}/status/{sid}"
        api = f"https://api.fxtwitter.com/{t.get('user') or 'i'}/status/{sid}"
        items: list[tuple[str, str, str, dict]] = []  # (url, name, role, meta)
        tweet = None
        try:
            r = net.get(api)
            if r is not None and r.status_code == 200:
                tweet = (r.json() or {}).get("tweet")
            code = r.status_code if r is not None else net.blocked.get(net.host(api))
        except Exception as e:
            code = None
        if tweet:
            (jdir / f"{sid}.json").write_text(json.dumps(tweet, ensure_ascii=False))
            post_url = tweet.get("url") or post_url
            q = tweet.get("quote") or {}
            for who, tw in (("post", tweet), ("quoted", q)):
                for i, m in enumerate(((tw.get("media") or {}).get("all")) or [], 1):
                    tid = tw.get("id") or sid
                    meta = {"post_url": tw.get("url"), "author": (tw.get("author") or {}).get("screen_name"),
                            "post_text": (tw.get("text") or "")[:300], "role": who}
                    if m.get("type") in ("video", "gif"):
                        items.append((best_video_url(m), f"x_{tid}_video_{i:02d}", who, meta))
                    elif m.get("type") == "photo":
                        u = m.get("url") or ""
                        items.append((u + ("?name=orig" if "?" not in u else ""), f"x_{tid}_image_{i:02d}", who, meta))
            log(fh, **base, url=api, status="fetched" if items else "not_found", http_status=code,
                local_path=str(jdir / f"{sid}.json"), kind="x_post_json", post_url=post_url,
                note=f"fxtwitter post JSON: {len(items)} media item(s)" + ("; reply to status %s" % tweet.get("replying_to_status") if tweet.get("replying_to_status") else "")
                     + ("; quotes %s" % q.get("url") if q else ""))
        else:
            log(fh, **base, url=api, status="blocked" if code in (403, 429) else "not_found", http_status=code,
                kind="x_post_json", post_url=post_url, note="fxtwitter returned no post (deleted, protected, or API refused)")
            if t.get("mp4"):
                items.append((t["mp4"], f"x_{sid}_video_01", "post",
                              {"post_url": post_url, "role": "post", "note": f"MP4 URL from {t.get('listed_in')} text.md"}))
        for url, name, who, meta in items:
            if not url:
                continue
            res = net.download(url, SCRATCH / src / name)
            if res.get("local_path"):
                res.update(probe(res["local_path"]))
            log(fh, **base, url=url, kind="x_media", **meta, **res)
            print(sid, src, name, res.get("status"), res.get("bytes"), res.get("duration_s"), flush=True)


def run_urls(targets: list[dict], fh, net: Net | None = None):
    """targets: [{source_id, idea, url, name, note?, kind?}] - plain public direct links."""
    net = net or Net()
    for t in targets:
        res = net.download(t["url"], SCRATCH / t["source_id"] / t["name"], gap=2.0)
        if res.get("local_path"):
            res.update(probe(res["local_path"]))
        note = "; ".join(x for x in (t.get("note"), res.pop("note", None)) if x)
        log(fh, source_id=t["source_id"], idea=t.get("idea", ""), url=t["url"], kind=t.get("kind", "direct_media"),
            post_url=t.get("post_url"), note=note, **res)
        print(t["source_id"], t["name"], res.get("status"), res.get("http_status"), res.get("bytes"), flush=True)


if __name__ == "__main__":
    mode, tpath, lpath = sys.argv[1:4]
    targets = json.load(open(tpath))
    with open(lpath, "a") as fh:
        if mode == "x":
            run_x(targets, fh)
        elif mode == "urls":
            run_urls(targets, fh)
        else:
            raise SystemExit("unknown mode")
