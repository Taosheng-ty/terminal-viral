"""Source-audit registry: append-only checkpoint state, compaction into
``data/source_audit.jsonl``, the manual acquisition queue and the acquisition report.

Everything here is offline and derived from the state file + discovery corpus, so reports can
be regenerated at any time with ``python -m wowbench.acquire --report-only``.
"""
from __future__ import annotations

import json
import os
import threading
from collections import Counter, defaultdict
from pathlib import Path
from typing import Iterable, Optional

from .ingest import REPO_ROOT, SourceTask, load_candidates
from .schema import SourceAudit

DATA = REPO_ROOT / "data"
STATE_PATH = DATA / "source_audit.state.jsonl"      # append-only checkpoint log (one row per attempt)
AUDIT_PATH = DATA / "source_audit.jsonl"            # compacted: one row per deduped source
MANUAL_QUEUE_PATH = DATA / "manual_queue.jsonl"
REPORT_PATH = DATA / "acquisition_report.md"
MANUAL_MARKER = "<!-- MANUAL-NOTES: text below this line is hand-written and preserved when the report is regenerated -->"

# kept in sync with acquire/base.py (duplicated here so this module has no network-layer imports)
PRIMARY_ROLES = {"post_video", "post_image", "post_audio", "quoted_post_video", "quoted_post_image",
                 "embedded_post_video", "embedded_post_image", "linked_video", "linked_audio",
                 "linked_document", "downloaded_video", "manual_supplied", "article_video", "article_audio"}
ARTICLE_ROLES = {"article_image"}
CONTENT_ROLES = PRIMARY_ROLES | ARTICLE_ROLES
DONE_STATUSES = {"obtained", "text_only_obtained", "authorized_download_available", "no_media"}
BLOCKER_STATUSES = {"manual_required", "permission_required"}


class StateStore:
    """Append-only JSONL checkpoint. The latest row per source_id wins; ``attempts`` accumulates."""

    def __init__(self, path: Path = STATE_PATH):
        self.path = Path(path)
        self._lock = threading.Lock()
        self.latest: dict[str, SourceAudit] = {}
        self.load()

    def load(self) -> None:
        self.latest = {}
        if not self.path.exists():
            return
        with open(self.path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = SourceAudit.model_validate_json(line)
                except Exception:
                    continue          # a torn last line after a crash is ignored
                self.latest[row.source_id] = row

    def attempts(self, source_id: str) -> int:
        r = self.latest.get(source_id)
        return r.attempts if r else 0

    def append(self, row: SourceAudit) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(row.model_dump_json() + "\n")
                f.flush()
                os.fsync(f.fileno())
            self.latest[row.source_id] = row


def should_run(row: Optional[SourceAudit], *, resume: bool, retry_failed: bool,
               retry_statuses: Iterable[str] = ()) -> bool:
    """Selection rule for the runner.
    - no flags: (re)process everything selected.
    - --resume: only sources with no recorded attempt.
    - --retry-failed: additionally re-run rows whose status is ``failed``.
    - --retry-status S: additionally re-run rows with status S (e.g. manual_required after cookies were added).
    ``obtained`` rows are never refetched under --resume / --retry-*."""
    retry_statuses = set(retry_statuses)
    if not (resume or retry_failed or retry_statuses):
        return True
    if row is None or row.attempts == 0:
        return True
    if row.acquisition_status == "obtained":
        return False
    if retry_failed and row.acquisition_status == "failed":
        return True
    return row.acquisition_status in retry_statuses


def placeholder(task: SourceTask) -> SourceAudit:
    return SourceAudit(source_id=task.source_id, candidate_ids=list(task.candidate_ids), source_url=task.source_url,
                       canonical_url=task.canonical_url, original_url=task.original_url, platform=task.platform,
                       title=task.title_hint, acquisition_status="not_attempted", notes="no attempt recorded yet")


def compact(tasks: list[SourceTask], state: StateStore, path: Path = AUDIT_PATH) -> list[SourceAudit]:
    """One row per deduped source, inventory order. Candidate links are refreshed from the inventory."""
    rows = []
    for t in tasks:
        r = state.latest.get(t.source_id)
        if r is None:
            r = placeholder(t)
        else:
            r = r.model_copy(update={"candidate_ids": list(t.candidate_ids)})
        rows.append(r)
    tmp = Path(str(path) + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        for r in rows:
            f.write(r.model_dump_json() + "\n")
    os.replace(tmp, path)
    return rows


def load_audit(path: Path = AUDIT_PATH) -> list[SourceAudit]:
    with open(path, encoding="utf-8") as f:
        return [SourceAudit.model_validate_json(l) for l in f if l.strip()]


# ---------------------------------------------------------------- manual queue
HUMAN_NEEDS = {
    "youtube": "Either export your own browser cookies (Netscape format) to secrets/cookies/youtube.txt and re-run "
               "`python -m wowbench.acquire --platform youtube --retry-status manual_required`, or obtain the video file "
               "through a permitted route (creator-provided original / own export) and ingest it with "
               "`python -m wowbench.acquire --ingest-manual <source_id> <file>...`.",
    "bilibili": "Export browser cookies to secrets/cookies/bilibili.txt and re-run with `--platform bilibili --retry-status "
                "manual_required`, or supply the video file via `--ingest-manual`.",
    "douyin": "Export fresh browser cookies to secrets/cookies/douyin.txt and re-run with `--platform douyin --retry-status "
              "manual_required`, or save the video with the app's own save feature (if the creator allows it) and `--ingest-manual` it.",
    "xiaohongshu": "Open the note in a signed-in RedNote/Xiaohongshu session (it may be deleted or region-locked); if it is "
                   "viewable and the creator allows saving, save the images/video and `--ingest-manual` them.",
    "weibo": "Open the post while signed in to Weibo; save the attached video/images (or record the original author link) "
             "and `--ingest-manual` them.",
    "reddit": "Open the post in a signed-in browser (reddit.com blocks this IP anonymously and the public archive has no copy); "
              "save the post text plus attached images/video (or supply Reddit API credentials for a later adapter) and "
              "`--ingest-manual` the files.",
    "linuxdo": "Open the topic in a browser (Cloudflare challenged this client); save the first post and its images and `--ingest-manual` them.",
    "linkedin": "Open the post while signed in to LinkedIn; save the attached media if permitted and `--ingest-manual` it.",
}
DEFAULT_NEED = ("Open the URL in a normal browser (the site blocked or challenged this automated client); save the page as "
                "PDF/HTML plus any experiment media and `--ingest-manual` them, or confirm the page is gone.")
_PLATFORM_VALUE = {"reddit": 5, "youtube": 5, "bilibili": 5, "douyin": 5, "xiaohongshu": 4, "weibo": 3, "linkedin": 1}


def candidate_interest(c: dict) -> float:
    """Heuristic 'interestingness' in [0, 5] from discovery metadata (no model judgement)."""
    s = 0.0
    ih = c.get("interest_hypothesis")
    if isinstance(ih, (int, float)):
        s += float(ih)
    else:
        s += 2.5
    modality = str(c.get("modality") or "")
    if any(k in modality for k in ("视频", "音频", "录屏", "video", "audio")):
        s += 0.5
    if str(c.get("collection_round") or "") == "v0.1" or "curated" in str(c.get("benchmark_status") or ""):
        s += 0.5
    if str(c.get("reproducibility") or "").startswith("high"):
        s += 0.5
    return min(s, 5.0)


def build_manual_queue(rows: list[SourceAudit], candidates: dict[str, dict], path: Path = MANUAL_QUEUE_PATH) -> list[dict]:
    out = []
    for r in rows:
        if r.acquisition_status not in BLOCKER_STATUSES:
            continue
        cands = [candidates.get(c, {"id": c}) for c in r.candidate_ids]
        interest = max((candidate_interest(c) for c in cands), default=0.0)
        priority = round(10 * len(cands) + interest + 0.1 * _PLATFORM_VALUE.get(r.platform, 2), 2)
        out.append({
            "source_id": r.source_id, "url": r.source_url, "canonical_url": r.canonical_url, "platform": r.platform,
            "title": r.title, "access_status": r.access_status, "reason": r.error or r.notes,
            "human_must_supply": HUMAN_NEEDS.get(r.platform, DEFAULT_NEED),
            "already_saved": {"text_path": r.text_path, "files": [f.local_path for f in r.files]},
            "linked_candidate_ids": r.candidate_ids,
            "linked_candidate_tasks": [str(c.get("task") or "") for c in cands],
            "n_candidates": len(cands), "max_candidate_interest": round(interest, 2), "priority": priority,
        })
    out.sort(key=lambda d: (-d["priority"], d["platform"], d["source_id"]))
    with open(path, "w", encoding="utf-8") as f:
        for d in out:
            f.write(json.dumps(d, ensure_ascii=False) + "\n")
    return out


# ---------------------------------------------------------------- report
def _pct(n: int, d: int) -> str:
    return f"{n}/{d} ({(100.0 * n / d if d else 0):.1f}%)"


def _hb(n: float) -> str:
    for unit in ("B", "kB", "MB", "GB"):
        if n < 1000 or unit == "GB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1000.0
    return f"{n:.1f} GB"


def source_tier(r: SourceAudit) -> str:
    """'primary' = media attached to / directly linked from the post itself; 'article' = only inline
    article images/video; 'context' = only thumbnails/covers/og images; 'none'."""
    roles = {f.role for f in r.files}
    if roles & PRIMARY_ROLES:
        return "primary"
    if roles & ARTICLE_ROLES:
        return "article"
    return "context" if r.files else "none"


def _kinds(files) -> str:
    c = Counter(f.media_type for f in files)
    return ", ".join(f"{n} {k}" for k, n in sorted(c.items()))


def write_report(rows: list[SourceAudit], candidates: dict[str, dict], inventory_stats: Optional[dict] = None,
                 run_info: Optional[dict] = None, path: Path = REPORT_PATH, top_n: int = 40) -> dict:
    N = len(rows)
    attempted = [r for r in rows if r.attempts > 0]
    skipped_doc = [r for r in attempted if r.acquisition_status == "not_attempted"]
    viewable = [r for r in rows if r.access_status == "viewable"]
    tiers = {r.source_id: source_tier(r) for r in rows}
    with_any_file = [r for r in rows if r.files]
    with_content = [r for r in rows if tiers[r.source_id] in ("primary", "article")]
    primary = [r for r in rows if tiers[r.source_id] == "primary"]
    article = [r for r in rows if tiers[r.source_id] == "article"]
    with_text = [r for r in rows if r.text_path]
    linked = [r for r in rows if r.candidate_ids]
    status_c = Counter(r.acquisition_status for r in rows)
    access_c = Counter(r.access_status for r in rows)

    # candidates
    by_cand: dict[str, list[SourceAudit]] = defaultdict(list)
    for r in rows:
        for c in r.candidate_ids:
            by_cand[c].append(r)
    all_cands = sorted(set(candidates) | set(by_cand))
    NC = len(all_cands)
    cand_tier = {}
    for c in all_cands:
        ts = {tiers[r.source_id] for r in by_cand.get(c, [])}
        cand_tier[c] = "primary" if "primary" in ts else "article" if "article" in ts else \
            "text" if any(r.text_path for r in by_cand.get(c, [])) else "none"
    cand_c = Counter(cand_tier.values())

    # files (unique by sha256)
    seen: dict[str, tuple] = {}
    n_refs = 0
    for r in rows:
        for f in r.files:
            n_refs += 1
            seen.setdefault(f.sha256, (f, r))
    by_type: dict[tuple, list] = defaultdict(list)
    for f, r in seen.values():
        by_type[(f.media_type, "content" if f.role in CONTENT_ROLES else "context")].append(f)
    total_bytes = sum(f.bytes for f, _ in seen.values())

    L: list[str] = []
    A = L.append
    A("# WowBench Phase A - source acquisition and availability report")
    A("")
    if run_info:
        A(f"Generated {run_info.get('generated_at', '')}. Network: anonymous, single AWS IP, no cookies present in "
          f"`secrets/cookies/` ({run_info.get('cookies', 'none')}).")
        A("")
    A("**Read this first.** Counts below are of three different things and must not be mixed: *links* (deduplicated "
      "source URLs), *candidates* (discovery task ideas, many of which share one source), and *files/bytes* actually on "
      "disk. A viewable page is not an obtained experiment input. Thumbnails, covers and og:images are saved for "
      "context only and are never counted as acquired media.")
    A("")
    A("## 1. Headline numbers (every rate with its denominator)")
    A("")
    A("| metric | value | denominator |")
    A("|---|---|---|")
    A(f"| Deduplicated sources (links) | {N} | - |")
    A(f"| Candidates (task ideas) | {NC} | - |")
    A(f"| **Audit coverage**: sources with a recorded attempt or documented skip | {_pct(len(attempted), N)} | all deduped sources |")
    A(f"| ...of which documented skips (X profile/timeline leads, no request made) | {_pct(len(skipped_doc), N)} | all deduped sources |")
    A(f"| **Accessible-source rate**: `access_status=viewable` (source confirmed publicly reachable; for YouTube/Bilibili this is only the public metadata endpoint, the video itself was refused) | {_pct(len(viewable), N)} | all deduped sources |")
    retrieved = [r for r in rows if r.acquisition_status in ("obtained", "text_only_obtained")]
    A(f"| **Content-retrieved rate**: post/article body (and media, if any) actually fetched (`obtained` + `text_only_obtained`) | {_pct(len(retrieved), N)} | all deduped sources |")
    A(f"| Sources with some text saved (body, or only title/description for metadata-only platforms) | {_pct(len(with_text), N)} | all deduped sources |")
    A(f"| Sources with any file saved (incl. thumbnails/og images) | {_pct(len(with_any_file), N)} | all deduped sources |")
    A(f"| **Media-acquisition rate**: >=1 content media file (post media or in-article media; excludes thumbnails/covers/og images) | {_pct(len(with_content), N)} | all deduped sources |")
    A(f"| **Usable-media rate (strict)**: >=1 *primary* media file (attached to / directly linked from the post) | {_pct(len(primary), N)} | all deduped sources |")
    A(f"| Usable-media rate (lenient upper bound): strict + sources with only in-article images | {_pct(len(with_content), N)} | all deduped sources |")
    A(f"| Same, restricted to sources linked to >=1 candidate: strict | {_pct(sum(1 for r in linked if tiers[r.source_id] == 'primary'), len(linked))} | candidate-linked sources |")
    A(f"| Same, restricted to sources linked to >=1 candidate: lenient | {_pct(sum(1 for r in linked if tiers[r.source_id] in ('primary', 'article')), len(linked))} | candidate-linked sources |")
    A(f"| Candidates with >=1 source holding primary media | {_pct(cand_c['primary'], NC)} | all candidates |")
    A(f"| Candidates with only in-article images | {_pct(cand_c['article'], NC)} | all candidates |")
    A(f"| Candidates with text only (no content media) | {_pct(cand_c['text'], NC)} | all candidates |")
    A(f"| Candidates with nothing saved | {_pct(cand_c['none'], NC)} | all candidates |")
    A(f"| Sources in manual queue | {_pct(sum(status_c[s] for s in BLOCKER_STATUSES), N)} | all deduped sources |")
    A("")
    A("### How \"usable media\" was judged")
    A("")
    A("Automatically, by the *role* each file has in the post (`MediaFile.role`), not by a model looking at it:")
    A("")
    A("- **primary** (`post_video`, `post_image`, `quoted_post_*`, `embedded_post_*`, `article_video`, `article_audio`, "
      "`linked_*`, `downloaded_video`, `manual_supplied`): media attached to the X/Reddit post itself, to a post it quotes "
      "or that an article embeds, or a video/audio/PDF file hosted in or linked directly from the page. For user-test "
      "posts this is usually the demo recording or the input image, but it can equally be a *screenshot of the model's "
      "answer*, a screen recording that already shows the answer, or the model's *output* video. Whether it is a clean "
      "experiment input (and where the reveal starts) is Phase B's Input-Reveal segmentation job.")
    A("- **article** (`article_image`): inline images of a blog/note/forum/README. Plausible but weaker: these mix test "
      "inputs, result screenshots, UI captures and decorative figures. Counted only in the *lenient* rate.")
    A("- **context** (`thumbnail`, `cover`, `og_image`, `subtitle`): never counted as acquired media.")
    A("")
    A("Images under 5 kB or with a short side under 160-200 px, SVGs and avatar/logo/badge URLs are dropped at download time. "
      "No file has been human-verified as an experiment input; see the spot check in section 7 (if present).")
    A("")
    A("## 2. Status distributions")
    A("")
    A(f"`acquisition_status` (denominator {N} deduped sources):")
    A("")
    A("| acquisition_status | sources | meaning here |")
    A("|---|---:|---|")
    meaning = {
        "obtained": ">=1 content media file saved (primary or article tier)",
        "text_only_obtained": "post/article text saved; no content media found or the post has none",
        "manual_required": "media exists but needs a login/cookies/browser; metadata saved where public",
        "failed": "fetch error, post deleted/not found, or declared media not downloadable",
        "no_media": "page reachable but nothing extractable (JS shell / empty)",
        "not_attempted": "documented skip (profile/timeline lead) or never run",
        "permission_required": "creator permission needed", "authorized_download_available": "",
    }
    for s, n in status_c.most_common():
        A(f"| {s} | {n} | {meaning.get(s, '')} |")
    A("")
    A(f"`access_status` (denominator {N}): " + ", ".join(f"{k}={v}" for k, v in access_c.most_common()))
    A("")
    A("`source_kind`: " + ", ".join(f"{k}={v}" for k, v in Counter(r.source_kind for r in rows).most_common())
      + ". `original` = fetched from the platform hosting the creator's post (for X mirror links, the original post was "
        "fetched instead of the mirror); `secondary` = news/aggregator/curated list; `text_only` = source is inherently "
        "text or only text was retrievable; `unknown` = generic web page not classified.")
    A("")
    A("## 3. Per-platform breakdown")
    A("")
    A("Denominator of every cell is the platform's deduped source count (first column).")
    A("")
    A("| platform | sources | cand.-linked | viewable | text saved | primary media | article images only | thumb/og only | manual_required | failed | skipped | adapter |")
    A("|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|")
    plats = Counter(r.platform for r in rows)
    for p, n in plats.most_common():
        rs = [r for r in rows if r.platform == p]
        ad = Counter(r.adapter for r in rs if r.adapter).most_common(1)
        A(f"| {p} | {n} | {sum(1 for r in rs if r.candidate_ids)} | {sum(1 for r in rs if r.access_status == 'viewable')} | "
          f"{sum(1 for r in rs if r.text_path)} | {sum(1 for r in rs if tiers[r.source_id] == 'primary')} | "
          f"{sum(1 for r in rs if tiers[r.source_id] == 'article')} | {sum(1 for r in rs if tiers[r.source_id] == 'context')} | "
          f"{sum(1 for r in rs if r.acquisition_status in BLOCKER_STATUSES)} | {sum(1 for r in rs if r.acquisition_status == 'failed')} | "
          f"{sum(1 for r in rs if r.acquisition_status == 'not_attempted')} | {ad[0][0] if ad else '-'} |")
    A("")
    A("## 4. Files and bytes on disk (counted separately from links and candidates)")
    A("")
    A(f"- file references in audit rows: {n_refs}; **unique files by sha256: {len(seen)}**; unique bytes: **{_hb(total_bytes)}** ({total_bytes} B)")
    A(f"- duplicate bytes avoided by sha256 de-duplication: {n_refs - len(seen)} file reference(s) point at already-stored content (hard links)")
    A(f"- text files (`text.md`, one per source with text; not in the table below): {len(with_text)}")
    A("")
    A("| media_type | class | unique files | bytes | total duration |")
    A("|---|---|---:|---:|---:|")
    for (mt, cls), fs in sorted(by_type.items()):
        dur = sum(f.duration_seconds or 0 for f in fs)
        A(f"| {mt} | {cls} | {len(fs)} | {_hb(sum(f.bytes for f in fs))} | {f'{dur / 60:.1f} min' if dur and mt in ('video', 'audio') else '-'} |")
    A("")
    role_c = Counter(f.role for f, _ in seen.values())
    A("By role: " + ", ".join(f"{k}={v}" for k, v in role_c.most_common()))
    A("")
    A("## 5. Blockers")
    A("")
    err_c: Counter = Counter()
    for r in rows:
        if r.acquisition_status in BLOCKER_STATUSES | {"failed", "no_media"}:
            err_c[(r.platform, r.acquisition_status, (r.error or "")[:110])] += 1
    A("| platform | status | n | reason (truncated) |")
    A("|---|---|---:|---|")
    for (p, s, e), n in sorted(err_c.items(), key=lambda kv: -kv[1])[:45]:
        A(f"| {p} | {s} | {n} | {e.replace('|', '/')} |")
    A("")
    A("Manual queue: `data/manual_queue.jsonl` (sorted by number of linked candidates, then candidate interest, then "
      "platform media value). Nothing was done to get around login walls, CAPTCHAs or bot checks.")
    A("")

    # ------------------------------------------------ top candidates
    def cand_files(c: str):
        fs = []
        for r in by_cand.get(c, []):
            for f in r.files:
                if f.role in CONTENT_ROLES:
                    fs.append((f, r))
        return fs

    def rank(c: str):
        fs = cand_files(c)
        prim = [f for f, _ in fs if f.role in PRIMARY_ROLES]
        has_v = any(f.media_type == "video" for f in prim)
        has_a = any(f.media_type == "audio" for f in prim)
        n_share = max((len(r.candidate_ids) for r in by_cand.get(c, [])), default=1)
        return (cand_tier[c] != "primary", not has_v, not has_a, n_share, -candidate_interest(candidates.get(c, {})), c)

    ranked = sorted([c for c in all_cands if cand_tier[c] in ("primary", "article")], key=rank)
    n_prim_c = sum(1 for c in ranked if cand_tier[c] == "primary")
    A(f"## 6. Candidates with obtained experiment media (top {top_n} of {len(ranked)})")
    A("")
    A(f"{n_prim_c} candidates have primary-tier media; {len(ranked) - n_prim_c} more have article-tier images only. "
      "Order: primary video, then primary images, then article-tier; within a tier, sources dedicated to a single "
      "candidate come first (a source shared by many candidates is less likely to contain each one's input). "
      "Paths are relative to the repo root. `tier` is the automatic role-based judgement from section 1, not a "
      "human validation.")
    A("")
    top = ranked[:top_n]
    for i, c in enumerate(top, 1):
        rec = candidates.get(c, {})
        fs = cand_files(c)
        srcs = by_cand.get(c, [])
        A(f"### {i}. {c} - {rec.get('task', '(no task text)')}")
        A("")
        A(f"- tier: **{cand_tier[c]}**; modality (discovery): {rec.get('modality', '?')}; cluster: {rec.get('cluster', '?')}; "
          f"content files: {_kinds([f for f, _ in fs])}")
        for r in srcs:
            if not any(f.role in CONTENT_ROLES for f in r.files):
                continue
            A(f"- source `{r.source_id}` ({r.platform}, shared by {len(r.candidate_ids)} candidate(s)): {r.original_url or r.canonical_url}")
            if r.text_path:
                A(f"  - text: `{r.text_path}`")
            shown = [f for f in r.files if f.role in CONTENT_ROLES]
            shown.sort(key=lambda f: (f.role not in PRIMARY_ROLES, f.media_type != "video"))
            for f in shown[:6]:
                dim = f"{f.width}x{f.height}" if f.width else ""
                dur = f", {f.duration_seconds:.0f}s" if f.duration_seconds else ""
                A(f"  - `{f.local_path}` ({f.role}, {f.media_type} {dim}{dur}, {_hb(f.bytes)})")
            if len(shown) > 6:
                A(f"  - ... and {len(shown) - 6} more content file(s) in `media/source/{r.source_id}/`")
        A("")
    if len(ranked) > top_n:
        A(f"Remaining {len(ranked) - top_n} candidates with content media (id: tier, files):")
        A("")
        for c in ranked[top_n:]:
            A(f"- {c}: {cand_tier[c]}, {_kinds([f for f, _ in cand_files(c)])} - {str(candidates.get(c, {}).get('task', ''))[:60]}")
        A("")
    summary = {
        "sources": N, "candidates": NC, "attempted": len(attempted), "documented_skips": len(skipped_doc),
        "viewable": len(viewable), "text_saved": len(with_text), "any_file": len(with_any_file),
        "content_media_sources": len(with_content), "primary_media_sources": len(primary),
        "article_only_sources": len(article), "status": dict(status_c), "access": dict(access_c),
        "candidates_primary": cand_c["primary"], "candidates_article": cand_c["article"],
        "candidates_text": cand_c["text"], "candidates_none": cand_c["none"],
        "unique_files": len(seen), "unique_bytes": total_bytes,
        "files_by_type": {f"{k[0]}/{k[1]}": [len(v), sum(f.bytes for f in v)] for k, v in sorted(by_type.items())},
        "top_candidates": top, "manual_queue": sum(status_c[s] for s in BLOCKER_STATUSES),
    }
    # hand-written notes (spot checks, caveats) live below this marker and survive regeneration
    extra = (run_info or {}).get("appendix_md")
    if extra is None and Path(path).exists():
        old = Path(path).read_text(encoding="utf-8")
        if MANUAL_MARKER in old:
            extra = old.split(MANUAL_MARKER, 1)[1].strip("\n")
    L.append(MANUAL_MARKER)
    if extra:
        L.append(extra)
    Path(path).write_text("\n".join(L) + "\n", encoding="utf-8")
    return summary
