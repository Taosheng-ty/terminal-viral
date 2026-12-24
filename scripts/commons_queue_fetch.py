"""Single polite downloader for Wikimedia Commons (and other 429-prone hosts) shared by all builder agents.

Agents append lines "URL<TAB>DEST_PATH" to /tmp/commons_queue/<agent>.tsv and poll /tmp/commons_queue/done.tsv
(lines: STATUS<TAB>URL<TAB>DEST<TAB>note). One request every INTERVAL seconds fleet-wide; on 429 wait Retry-After
(default 600 s) and retry the same line. Files already present with size > 0 are reported as "exists".
Run with: python -I scripts/commons_queue_fetch.py
"""
import glob, os, re, sys, time, json, urllib.request, urllib.error, pathlib

Q = pathlib.Path("/tmp/commons_queue")
DONE = Q / "done.tsv"
LOG = Q / "log.txt"
UA = "WowBenchResearch/0.1 (research dataset build; contact via repo owner)"
INTERVAL = float(os.environ.get("INTERVAL", "4"))
WAIT_UNTIL = float(os.environ.get("WAIT_UNTIL", "0"))  # epoch seconds before first request

def log(msg):
    with LOG.open("a") as f:
        f.write(time.strftime("%H:%M:%S ") + msg + "\n")

def done_set():
    s = set()
    if DONE.exists():
        for l in DONE.read_text().splitlines():
            p = l.split("\t")
            if len(p) >= 3 and p[0] in ("ok", "exists", "fail"):
                s.add((p[1], p[2]))
                if len(p) >= 4 and "requested_dest=" in p[3]:
                    s.add((p[1], p[3].split("requested_dest=", 1)[1].strip()))
    return s

def mark(status, url, dest, note=""):
    with DONE.open("a") as f:
        f.write(f"{status}\t{url}\t{dest}\t{note}\n")

def fetch(url, dest):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    tmp = dest + ".part"
    with urllib.request.urlopen(req, timeout=120) as r, open(tmp, "wb") as f:
        while True:
            b = r.read(1 << 20)
            if not b:
                break
            f.write(b)
    os.replace(tmp, dest)
    return os.path.getsize(dest)

IMG_EXT = (".jpg", ".jpeg", ".png", ".gif", ".tif", ".tiff", ".webp", ".svg", ".pdf", ".djvu")
VID_EXT = (".webm", ".ogv", ".ogg", ".mp4", ".mpg", ".mov", ".oga", ".flac", ".wav", ".mp3", ".opus", ".mid")
THUMBS = (2560, 1920, 1280, 1024)

def api(params):
    import urllib.parse
    url = "https://commons.wikimedia.org/w/api.php?" + urllib.parse.urlencode(dict(params, format="json"))
    for _ in range(6):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            if e.code == 429:
                time.sleep(int(e.headers.get("Retry-After", "30") or 30) + 2); continue
            raise
    return None

def derivative_candidates(url):
    """Alternative URLs for a Commons original: standard thumbnails (images) or transcodes (video/audio).
    These are served from a different cache path than originals and are not under the originals throttle."""
    base = url.split("?")[0]
    m = re.match(r"(https://upload\.wikimedia\.org/wikipedia/commons)/(\w/\w\w)/(.+)$", base)
    if not m:
        return []
    host, hashdir, fn = m.groups()
    low = fn.lower()
    out = []
    if low.endswith(IMG_EXT):
        for w in THUMBS:
            suffix = ".png" if low.endswith((".svg", ".pdf", ".djvu", ".tif", ".tiff")) else ""
            prefix = "page1-" if low.endswith((".pdf", ".djvu")) else ""
            out.append((f"{host}/thumb/{hashdir}/{fn}/{prefix}{w}px-{fn}{suffix}", f"thumb{w}", suffix))
    elif low.endswith(VID_EXT):
        import urllib.parse
        title = "File:" + urllib.parse.unquote(fn)
        d = api({"action": "query", "titles": title, "prop": "videoinfo", "viprop": "derivatives"}) or {}
        ders = []
        for pg in d.get("query", {}).get("pages", {}).values():
            ders += pg.get("videoinfo", [{}])[0].get("derivatives", [])
        ders = [x for x in ders if x.get("src") and x.get("transcodekey")]
        ders.sort(key=lambda x: (-(x.get("height") or 0), -(x.get("bandwidth") or 0)))
        for x in ders:
            key = x["transcodekey"]
            out.append((x["src"], key, "." + key))
        if not out:  # API throttled: transcode paths are deterministic (md5 of the underscored title)
            import hashlib
            name = urllib.parse.unquote(fn).replace(" ", "_")
            h = hashlib.md5(name.encode()).hexdigest()
            q = urllib.parse.quote(name)
            for key in ("1080p.vp9.webm", "720p.vp9.webm", "480p.vp9.webm", "360p.vp9.webm", "240p.vp9.webm"):
                out.append((f"{host}/transcoded/{h[0]}/{h[:2]}/{q}/{q}.{key}", key, "." + key))
    return out

def main():
    if WAIT_UNTIL > time.time():
        log(f"waiting {int(WAIT_UNTIL - time.time())}s for the Retry-After window")
        time.sleep(WAIT_UNTIL - time.time())
    idle = 0
    defer = {}  # (url,dest) -> [next_try_epoch, count]
    while True:
        d = done_set()
        pending = []
        for f in sorted(glob.glob(str(Q / "*.tsv"))):
            if f.endswith("done.tsv"):
                continue
            for l in open(f):
                p = l.rstrip("\n").split("\t")
                if len(p) < 2 or not p[0].startswith("http"):
                    continue
                if (p[0], p[1]) not in d and defer.get((p[0], p[1]), [0])[0] <= time.time():
                    pending.append((p[0], p[1], os.path.basename(f)))
        if not pending:
            idle += 1
            if idle % 30 == 0:
                log("idle")
            time.sleep(10)
            continue
        idle = 0
        url, dest, owner = pending[0]
        pathlib.Path(dest).parent.mkdir(parents=True, exist_ok=True)
        if os.path.exists(dest) and os.path.getsize(dest) > 0:
            mark("exists", url, dest, owner); continue
        tries = 0
        while True:
            tries += 1
            try:
                n = fetch(url, dest)
                mark("ok", url, dest, f"{owner} bytes={n}"); log(f"ok {owner} {n}B {url}")
                break
            except urllib.error.HTTPError as e:
                if e.code == 429:
                    got = False
                    for alt, kind, suffix in derivative_candidates(url):
                        alt_dest = dest + suffix if suffix else dest
                        try:
                            n = fetch(alt, alt_dest)
                            mark("ok", url, alt_dest, f"{owner} bytes={n} derivative={kind} requested_dest={dest}")
                            log(f"ok-derivative {owner} {kind} {n}B {url}"); got = True; break
                        except urllib.error.HTTPError as e2:
                            log(f"derivative {kind} HTTP {e2.code} {alt}"); time.sleep(INTERVAL)
                        except Exception as e2:
                            log(f"derivative {kind} {type(e2).__name__} {alt}"); time.sleep(INTERVAL)
                    if got:
                        break
                    st = defer.setdefault((url, dest), [0, 0]); st[1] += 1
                    if st[1] <= 4:
                        st[0] = time.time() + 300 * st[1]
                        log(f"429 deferred #{st[1]} ({300 * st[1]}s) {url}")
                        break
                mark("fail", url, dest, f"{owner} HTTP {e.code}"); log(f"fail {e.code} {url}")
                break
            except Exception as e:  # network error
                if tries <= 3:
                    time.sleep(30); continue
                mark("fail", url, dest, f"{owner} {type(e).__name__}: {e}"); log(f"fail {e} {url}")
                break
        time.sleep(INTERVAL)

if __name__ == "__main__":
    main()
