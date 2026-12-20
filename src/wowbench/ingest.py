"""Discovery-corpus ingestion: URL canonicalisation, platform detection, candidate -> source
mapping and de-duplication. Pure/offline: nothing here touches the network.

``build_inventory()`` returns one :class:`SourceTask` per *underlying post* (deduped by
canonical URL). Records without a ``source_id`` in the discovery files get a synthesized
``SRCX-<sha1[:10]>`` id derived from the canonical URL, so ids are stable across runs.
"""
from __future__ import annotations

import hashlib
import json
import re
from collections import Counter, OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Optional
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit, urlunsplit

REPO_ROOT = Path(__file__).resolve().parents[2]
DISCOVERY_DIR = REPO_ROOT / "data" / "discovery"

# ---------------------------------------------------------------- canonical URLs
TRACKING_PARAMS = {
    "fbclid", "gclid", "dclid", "msclkid", "igshid", "mc_cid", "mc_eid", "si", "feature", "ref", "ref_src",
    "ref_url", "referrer", "source", "share_id", "share_from", "share_source", "share_medium", "from",
    "spm_id_from", "vd_source", "trk", "trackingid", "hl", "tl", "lang", "locale", "s", "t", "cursor",
    "context", "rdt", "app_platform", "app_version", "ignoreengage", "xsec_token", "xsec_source",
    "_r", "sk", "amp", "cmpid", "ncid", "guccounter", "guce_referrer", "guce_referrer_sig", "filter",
}
TRACKING_PREFIXES = ("utm_", "spm", "share_", "pk_", "mtm_", "hsa_", "__")

X_HOSTS = {"x.com", "twitter.com", "fxtwitter.com", "vxtwitter.com", "fixupx.com", "fixvx.com", "twitt.re"}
# third-party read-only front-ends that mirror X under the same /<user>/status/<id> path layout
X_MIRROR_RE = re.compile(r"(^|\.)(nitter\.[a-z.]+|xitter\.[a-z]+|teapaw\.org|teapawt\.(org|net)|sotwe\.com|"
                         r"twstalker\.com|xcancel\.com|threadreaderapp\.com|twiiit\.com)$")
X_RESERVED = {"i", "home", "search", "explore", "hashtag", "intent", "share", "settings", "thread", "tag", "topic"}
_STRIP_PREFIX = ("www.", "m.", "mobile.", "amp.")


def _host(netloc: str) -> str:
    h = netloc.lower().split("@")[-1]
    if h.endswith(":443") or h.endswith(":80"):
        h = h.rsplit(":", 1)[0]
    return h


def _bare(host: str) -> str:
    for p in _STRIP_PREFIX:
        if host.startswith(p) and host.count(".") >= 2:
            return host[len(p):]
    return host


def is_x_mirror_host(host: str) -> bool:
    return bool(X_MIRROR_RE.search(_bare(_host(host))))


def x_status_ref(url: str) -> Optional[tuple[str, str]]:
    """(user, status_id) if ``url`` is an X post (or a mirror of one), else None."""
    sp = urlsplit(url)
    host = _bare(_host(sp.netloc))
    if not (host in X_HOSTS or is_x_mirror_host(host)):
        return None
    if host == "threadreaderapp.com":
        m = re.match(r"^/thread/(\d{6,25})", sp.path)
        return ("i", m.group(1)) if m else None
    m = re.match(r"^/([A-Za-z0-9_]{1,20})/(?:status|statuses|article)/(\d{6,25})", sp.path)
    if m:
        return m.group(1), m.group(2)
    m = re.match(r"^/i/(?:web/)?status/(\d{6,25})", sp.path)
    if m:
        return "i", m.group(1)
    return None


def youtube_id(url: str) -> Optional[str]:
    sp = urlsplit(url)
    host = _bare(_host(sp.netloc))
    if host == "youtu.be":
        vid = sp.path.strip("/").split("/")[0]
        return vid or None
    if host in ("youtube.com", "music.youtube.com", "youtube-nocookie.com"):
        if sp.path == "/watch":
            return dict(parse_qsl(sp.query)).get("v")
        m = re.match(r"^/(?:shorts|embed|live|v)/([A-Za-z0-9_-]{6,})", sp.path)
        if m:
            return m.group(1)
    return None


def reddit_ref(url: str) -> Optional[tuple[str, Optional[str]]]:
    """(post_id, comment_id|None) for reddit post / comment permalinks."""
    sp = urlsplit(url)
    host = _host(sp.netloc)
    if host == "redd.it":
        pid = sp.path.strip("/")
        return (pid, None) if re.fullmatch(r"[a-z0-9]{5,10}", pid) else None
    if not (host == "reddit.com" or host.endswith(".reddit.com")):
        return None
    m = re.search(r"/comments/([a-z0-9]{5,10})(?:/[^/]*(?:/([a-z0-9]{5,10}))?)?", sp.path)
    if m:
        return m.group(1), m.group(2)
    return None


def bilibili_ref(url: str) -> Optional[str]:
    sp = urlsplit(url)
    if not _host(sp.netloc).endswith("bilibili.com"):
        return None
    m = re.search(r"/video/(BV[0-9A-Za-z]{10}|av\d+)", sp.path)
    return m.group(1) if m else None


def canonicalize_url(url: str) -> str:
    """Stable identity for "the same underlying post".

    Strips tracking params/fragments, normalises scheme + host (www./m./mobile.), and maps
    platform-specific variants (youtu.be, shorts, X mirrors, old.reddit, ...) onto a single form.
    The result is a dedupe key and a human-usable URL; fetching still uses per-adapter endpoints.
    """
    url = (url or "").strip()
    if not url:
        return ""
    if "://" not in url:
        url = "https://" + url
    sp = urlsplit(url)
    host = _host(sp.netloc)
    bare = _bare(host)

    vid = youtube_id(url)
    if vid:
        return f"https://www.youtube.com/watch?v={vid}"
    xr = x_status_ref(url)
    if xr:
        return f"https://x.com/{xr[0]}/status/{xr[1]}"
    if bare in X_HOSTS or is_x_mirror_host(host):
        user = sp.path.strip("/").split("/")[0]
        if user and user.lower() not in X_RESERVED:
            return f"https://x.com/{user}"  # profile / timeline page, not a post
    rr = reddit_ref(url)
    if rr:
        return f"https://www.reddit.com/comments/{rr[0]}" + (f"/_/{rr[1]}" if rr[1] else "")
    bv = bilibili_ref(url)
    if bv:
        return f"https://www.bilibili.com/video/{bv}"
    if bare in ("douyin.com", "iesdouyin.com"):
        m = re.search(r"/(?:video|note)/(\d{8,25})", sp.path)
        if m:
            return f"https://www.douyin.com/video/{m.group(1)}"
    if bare in ("xiaohongshu.com", "rednote.com"):
        m = re.search(r"/(?:explore|discovery/item|notes?)/([0-9a-f]{16,32})", sp.path)
        if m:
            return f"https://www.xiaohongshu.com/explore/{m.group(1)}"
    if bare in ("weibo.com", "weibo.cn"):
        m = re.search(r"/detail/(\d{8,25})", sp.path)
        if m:
            return f"https://weibo.com/detail/{m.group(1)}"
    if bare == "note.com":
        m = re.match(r"^/([^/]+)/n/(n[0-9a-f]{8,})", sp.path)
        if m:
            return f"https://note.com/{m.group(1)}/n/{m.group(2)}"
    if bare == "linux.do":
        m = re.match(r"^/t/[^/]+/(\d+)(?:/(\d+))?", sp.path)
        if m:
            return f"https://linux.do/t/topic/{m.group(1)}" + (f"/{m.group(2)}" if m.group(2) and m.group(2) != "1" else "")
    if bare == "news.ycombinator.com" and sp.path == "/item":
        iid = dict(parse_qsl(sp.query)).get("id")
        if iid:
            return f"https://news.ycombinator.com/item?id={iid}"
    if bare == "github.com":
        path = re.sub(r"\.git$", "", sp.path.rstrip("/"))
        return f"https://github.com{path}"

    # generic
    q = [(k, v) for k, v in parse_qsl(sp.query, keep_blank_values=True)
         if k.lower() not in TRACKING_PARAMS and not k.lower().startswith(TRACKING_PREFIXES)]
    q.sort()
    path = sp.path or "/"
    if len(path) > 1 and path.endswith("/"):
        path = path.rstrip("/")
    path = re.sub(r"/(index\.html?|amp)$", "", path) or "/"
    return urlunsplit(("https", bare if host.startswith(("www.", "m.", "mobile.", "amp.")) else host, path, urlencode(q), ""))


PLATFORM_BY_HOST = [
    ("youtube.com", "youtube"), ("x.com", "x"), ("reddit.com", "reddit"), ("bilibili.com", "bilibili"),
    ("b23.tv", "bilibili"), ("douyin.com", "douyin"), ("xiaohongshu.com", "xiaohongshu"),
    ("xhslink.com", "xiaohongshu"), ("rednote.com", "xiaohongshu"), ("weibo.com", "weibo"), ("weibo.cn", "weibo"),
    ("note.com", "note"), ("linux.do", "linuxdo"), ("news.ycombinator.com", "hackernews"),
    ("github.com", "github"), ("raw.githubusercontent.com", "github"), ("linkedin.com", "linkedin"),
]


def detect_platform(url: str) -> str:
    """Platform key for routing; accepts raw or canonical URLs."""
    host = _bare(_host(urlsplit(canonicalize_url(url)).netloc))
    for suffix, name in PLATFORM_BY_HOST:
        if host == suffix or host.endswith("." + suffix):
            return name
    return "web"


def synth_source_id(canonical_url: str) -> str:
    return "SRCX-" + hashlib.sha1(canonical_url.encode("utf-8")).hexdigest()[:10]


# ---------------------------------------------------------------- inventory
@dataclass
class SourceTask:
    source_id: str
    source_url: str                       # URL as listed in the discovery corpus (primary record)
    canonical_url: str
    platform: str
    candidate_ids: list[str] = field(default_factory=list)
    alias_source_ids: list[str] = field(default_factory=list)   # other discovery records merged into this one
    alias_urls: list[str] = field(default_factory=list)
    original_url: Optional[str] = None    # e.g. x.com URL when the corpus only listed a mirror
    title_hint: Optional[str] = None
    review_status: Optional[str] = None
    origin_files: list[str] = field(default_factory=list)
    is_mirror_url: bool = False

    def to_json(self) -> dict:
        return self.__dict__.copy()


def read_jsonl(path: Path) -> list[dict]:
    rows = []
    if not path.exists():
        return rows
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                rows.append(json.loads(line))
    return rows


def load_discovery(discovery_dir: Path = DISCOVERY_DIR) -> dict[str, list[dict]]:
    """Load whichever discovery files exist (schema-detected by filename; missing files are OK)."""
    out: dict[str, list[dict]] = {}
    for p in sorted(Path(discovery_dir).glob("*.jsonl")):
        out[p.name] = read_jsonl(p)
    return out


def _pick(d: dict[str, list[dict]], needle: str) -> tuple[str, list[dict]]:
    names = sorted(n for n in d if needle in n)
    return (names[-1], d[names[-1]]) if names else ("", [])   # newest version wins


def build_inventory(discovery: Optional[dict[str, list[dict]]] = None) -> tuple[list[SourceTask], dict]:
    """Return (deduped source tasks, stats). Every candidate URL ends up in exactly one task."""
    d = discovery if discovery is not None else load_discovery()
    src_name, sources = _pick(d, "_sources")
    case_name, cases = _pick(d, "_cases")
    spec_rows = [(n, r) for n in sorted(d) if "task_specs" in n for r in d[n]]
    lead_rows = [(n, r) for n in sorted(d) if "leads" in n for r in d[n]]

    groups: "OrderedDict[str, dict]" = OrderedDict()
    stats = {"files": {n: len(r) for n, r in d.items()}, "source_records": len(sources), "candidates": len(cases),
             "raw_url_mentions": 0, "synthesized_ids": 0, "urls_without_source_record": 0}

    def add(url: str, *, sid=None, cands: Iterable[str] = (), title=None, review=None, origin="",
            original=None, from_sources=False):
        if not url or not isinstance(url, str) or not url.startswith(("http://", "https://")):
            return
        stats["raw_url_mentions"] += 1
        canon = canonicalize_url(url)
        g = groups.setdefault(canon, {"records": [], "cands": [], "titles": [], "origins": [], "original": None,
                                      "in_sources": False})
        if url not in [r["url"] for r in g["records"]] or sid:
            g["records"].append({"url": url, "sid": sid, "review": review})
        for c in cands:
            if c and c not in g["cands"]:
                g["cands"].append(c)
        if title and title not in g["titles"]:
            g["titles"].append(title)
        if origin and origin not in g["origins"]:
            g["origins"].append(origin)
        if original and not g["original"]:
            g["original"] = original
        g["in_sources"] = g["in_sources"] or from_sources

    for r in sources:
        add(r.get("url"), sid=r.get("source_id"), cands=r.get("linked_case_ids") or [],
            title=r.get("title") or r.get("title_or_task_hint"), review=r.get("review_status"),
            origin=src_name, from_sources=True)
    for name, rows in ((case_name, cases),):
        for c in rows:
            add(c.get("source_url"), cands=[c.get("id")], title=c.get("source_title"), origin=name,
                original=c.get("original_url_candidate"))
            if c.get("original_url_candidate"):
                add(c["original_url_candidate"], cands=[c.get("id")], origin=name)
    for name, c in spec_rows:
        add(c.get("source_url"), cands=[c.get("id")], title=c.get("source_title"), origin=name,
            original=c.get("original_url_candidate"))
    for name, c in lead_rows:
        add(c.get("source_url"), cands=[c.get("id")], origin=name)
        add(c.get("evidence_url"), cands=[c.get("id")], origin=name)

    tasks: list[SourceTask] = []
    used_ids: set[str] = set()
    for canon, g in groups.items():
        recs = g["records"]
        # primary: a record with a discovery source_id, then a non-mirror URL, then first seen
        recs_sorted = sorted(range(len(recs)), key=lambda i: (recs[i]["sid"] is None,
                                                              is_x_mirror_host(urlsplit(recs[i]["url"]).netloc), i))
        prim = recs[recs_sorted[0]]
        sid = prim["sid"]
        if not sid:
            sid = synth_source_id(canon)
            stats["synthesized_ids"] += 1
        if sid in used_ids:           # defensive: discovery ids are expected to be unique
            sid = f"{sid}-{hashlib.sha1(canon.encode()).hexdigest()[:4]}"
        used_ids.add(sid)
        if not g["in_sources"]:
            stats["urls_without_source_record"] += 1
        urls = list(OrderedDict.fromkeys(r["url"] for r in recs))
        mirror = is_x_mirror_host(urlsplit(prim["url"]).netloc)
        original = g["original"]
        if not original and x_status_ref(prim["url"]) and (mirror or canon != prim["url"]):
            original = canon
        tasks.append(SourceTask(
            source_id=sid, source_url=prim["url"], canonical_url=canon, platform=detect_platform(canon),
            candidate_ids=g["cands"], alias_source_ids=[r["sid"] for r in recs if r["sid"] and r["sid"] != sid],
            alias_urls=[u for u in urls if u != prim["url"]], original_url=original,
            title_hint=(g["titles"] or [None])[0], review_status=prim.get("review"),
            origin_files=g["origins"], is_mirror_url=mirror))
    stats["deduped_sources"] = len(tasks)
    stats["merged_duplicates"] = sum(len(t.alias_urls) for t in tasks)
    stats["platforms"] = dict(Counter(t.platform for t in tasks).most_common())
    all_c = {c.get("id") for c in cases} | {c.get("id") for _, c in spec_rows} | {c.get("id") for _, c in lead_rows}
    mapped = {c for t in tasks for c in t.candidate_ids}
    stats["candidate_ids_total"] = len(all_c)
    stats["candidate_ids_mapped"] = len(all_c & mapped)
    stats["candidate_ids_unmapped"] = sorted(all_c - mapped)
    stats["sources_with_candidates"] = sum(1 for t in tasks if t.candidate_ids)
    stats["sources_without_candidates"] = sum(1 for t in tasks if not t.candidate_ids)
    per_c = Counter(c for t in tasks for c in t.candidate_ids)
    stats["candidates_multi_source"] = sum(1 for v in per_c.values() if v > 1)
    return tasks, stats


def load_candidates(discovery: Optional[dict[str, list[dict]]] = None) -> dict[str, dict]:
    """candidate id -> record (newest file wins), across cases / task specs / leads."""
    d = discovery if discovery is not None else load_discovery()
    out: dict[str, dict] = {}
    for name in sorted(d):
        if "_sources" in name or "backlog" in name:
            continue
        for r in d[name]:
            if r.get("id"):
                out[r["id"]] = {**out.get(r["id"], {}), **r}
    return out


def write_inventory_md(tasks: list[SourceTask], stats: dict, path: Path) -> None:
    L = ["# WowBench discovery inventory (Phase A input)", "",
         "Generated by `wowbench.ingest.write_inventory_md`. Counts are of *discovery records and links*, "
         "not of validated tasks, unique experiments, or downloaded media.", "",
         "## Input files", "", "| file | records |", "|---|---:|"]
    for n, c in stats["files"].items():
        L.append(f"| `data/discovery/{n}` | {c} |")
    L += ["", "The idea backlog has no URLs and is ignored for acquisition. v0.3/v0.4 `new_task_specs` are subsets "
          "of the v0.4 cases file (same ids); they are still scanned so no URL is missed.", "",
          "## Normalisation and de-duplication", "",
          f"- source records in newest sources file: **{stats['source_records']}**",
          f"- candidate records in newest cases file: **{stats['candidates']}** "
          f"(distinct candidate ids across cases/specs/leads: {stats['candidate_ids_total']})",
          f"- URL mentions scanned (sources + cases + specs + leads, incl. `original_url_candidate`/`evidence_url`): {stats['raw_url_mentions']}",
          f"- **deduplicated sources (one per underlying post, by canonical URL): {stats['deduped_sources']}**",
          f"- duplicate URLs merged into another source (mirrors, tracking-param variants, mobile hosts): {stats['merged_duplicates']}",
          f"- sources whose id was synthesized (`SRCX-<sha1(canonical_url)[:10]>`, no `source_id` in discovery): {stats['synthesized_ids']}",
          f"- URLs present in cases/specs/leads but absent from the sources file: {stats['urls_without_source_record']}",
          f"- sources linked to >=1 candidate: {stats['sources_with_candidates']}; context-only leads with no candidate: {stats['sources_without_candidates']}",
          f"- candidates mapped to >=1 source: {stats['candidate_ids_mapped']} / {stats['candidate_ids_total']}"
          f" (unmapped: {', '.join(stats['candidate_ids_unmapped']) or 'none'})",
          f"- candidates mapped to more than one source: {stats['candidates_multi_source']}", "",
          "## Deduplicated sources by platform (router key)", "", "| platform | sources | with candidates | candidate links |", "|---|---:|---:|---:|"]
    for p, n in stats["platforms"].items():
        ts = [t for t in tasks if t.platform == p]
        L.append(f"| {p} | {n} | {sum(1 for t in ts if t.candidate_ids)} | {sum(len(t.candidate_ids) for t in ts)} |")
    merged = [t for t in tasks if t.alias_urls]
    L += ["", "## Merged duplicates", "", "| source_id | canonical_url | merged URLs |", "|---|---|---|"]
    for t in merged:
        L.append(f"| {t.source_id} | {t.canonical_url} | {'; '.join([t.source_url] + t.alias_urls)} |")
    prof = [t for t in tasks if t.platform == "x" and not x_status_ref(t.canonical_url)]
    L += ["", "## X profile/timeline leads (not posts)", "",
          f"{len(prof)} discovery URLs point at an X profile or timeline page on a mirror rather than at a post. "
          "They are recorded in the audit as skipped (profiles/timelines are out of scope for acquisition).", ""]
    for t in prof:
        L.append(f"- {t.source_id}: {t.source_url}")
    path.write_text("\n".join(L) + "\n", encoding="utf-8")
