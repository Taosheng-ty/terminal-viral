"""Resumable batch runner for Phase A.

    python -m wowbench.acquire --all                # whole corpus (default)
    python -m wowbench.acquire --resume             # only sources without a recorded attempt
    python -m wowbench.acquire --retry-failed       # re-run failed rows (implies not refetching obtained ones)
    python -m wowbench.acquire --platform youtube --retry-status manual_required   # after adding cookies
    python -m wowbench.acquire --ingest-manual SRC-001 /path/to/video.mp4          # no web request
    python -m wowbench.acquire --report-only

Every finished source is appended (fsync) to ``data/source_audit.state.jsonl`` before the next
one starts, so a crash or Ctrl-C loses at most the in-flight sources. Outputs are regenerated
from that state at the end of every invocation.
"""
from __future__ import annotations

import argparse
import shutil
import sys
import threading
import time
import traceback
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Callable, Optional

from .. import audit
from ..ingest import REPO_ROOT, SourceTask, build_inventory, load_candidates, write_inventory_md
from ..schema import SourceAudit
from .base import COOKIE_DIR, MEDIA_ROOT, Acq, Context, ShaIndex, utcnow
from .http import Fetcher, RateLimiter
from .router import ADAPTER_NAMES, adapter_for

DATA = REPO_ROOT / "data"


def interleave(tasks: list[SourceTask]) -> list[SourceTask]:
    """Round-robin by platform so per-host rate limits do not serialise the whole batch."""
    buckets: dict[str, list[SourceTask]] = defaultdict(list)
    for t in tasks:
        buckets[t.platform].append(t)
    out: list[SourceTask] = []
    while buckets:
        for p in list(buckets):
            out.append(buckets[p].pop(0))
            if not buckets[p]:
                del buckets[p]
    return out


def run_one(task: SourceTask, ctx: Context, state: audit.StateStore,
            adapter: Optional[Callable[[SourceTask, Context], SourceAudit]] = None) -> SourceAudit:
    """Run one source through its adapter. Never raises: any exception becomes a ``failed`` row."""
    fn = adapter or adapter_for(task.platform)
    prev = state.attempts(task.source_id)
    try:
        row = fn(task, ctx)
    except Exception as e:  # noqa: BLE001 - the batch must survive any adapter bug
        tb = traceback.extract_tb(e.__traceback__)
        where = f"{Path(tb[-1].filename).name}:{tb[-1].lineno}" if tb else "?"
        row = SourceAudit(source_id=task.source_id, candidate_ids=list(task.candidate_ids), source_url=task.source_url,
                          canonical_url=task.canonical_url, original_url=task.original_url, platform=task.platform,
                          adapter=ADAPTER_NAMES.get(task.platform), title=task.title_hint, access_status="unknown",
                          acquisition_status="failed", error=f"adapter exception {type(e).__name__}: {e} @ {where}"[:500],
                          checked_at=utcnow())
    row = row.model_copy(update={"attempts": prev + 1})
    old = state.latest.get(task.source_id)
    if old is not None and old.acquisition_status == "obtained" and row.acquisition_status != "obtained" \
            and all((ctx.repo_root / f.local_path).exists() for f in old.files):
        # a re-attempt must never downgrade a source whose media is already on disk
        row = old.model_copy(update={"attempts": prev + 1, "notes": (old.notes + " | " if old.notes else "") +
                                     f"re-attempt at {utcnow()} did not improve ({row.acquisition_status}: {(row.error or '')[:120]}); kept earlier result"})
    state.append(row)
    if row.acquisition_status in ("obtained", "text_only_obtained"):
        prune_unreferenced(row, ctx)
    return row


KEEP_NAMES = ("text.md", "meta.json")


def prune_unreferenced(row: SourceAudit, ctx: Context) -> int:
    """Delete leftovers of earlier attempts from this source's directory (files the current audit row
    no longer references). Text/metadata and manually supplied files are always kept."""
    d = ctx.media_root / row.source_id
    if not d.is_dir():
        return 0
    keep = {Path(f.local_path).name for f in row.files} | set(KEEP_NAMES)
    n = 0
    for p in d.iterdir():
        if p.is_file() and p.name not in keep and not p.name.startswith("manual_"):
            p.unlink(missing_ok=True)
            n += 1
    return n


def run_batch(tasks: list[SourceTask], ctx: Context, state: audit.StateStore, concurrency: int = 6,
              adapter: Optional[Callable] = None, log: Callable[[str], None] = print) -> list[SourceAudit]:
    done: list[SourceAudit] = []
    if not tasks:
        return done
    t0 = time.time()
    with ThreadPoolExecutor(max_workers=max(1, concurrency), thread_name_prefix="acq") as ex:
        futs = {ex.submit(run_one, t, ctx, state, adapter): t for t in tasks}
        try:
            for i, fut in enumerate(as_completed(futs), 1):
                row = fut.result()
                done.append(row)
                kinds = ",".join(sorted({f.media_type for f in row.files})) or "-"
                log(f"[{i}/{len(tasks)} {time.time() - t0:5.0f}s] {row.source_id:16s} {row.platform:11s} "
                    f"{row.acquisition_status:18s} files={len(row.files)}({kinds}) "
                    f"{(row.error or '')[:90]}")
        except KeyboardInterrupt:
            log("interrupted: cancelling queued sources (finished ones are checkpointed)")
            for f in futs:
                f.cancel()
            raise
    return done


def make_context() -> Context:
    return Context(fetcher=Fetcher(RateLimiter()), sha_index=ShaIndex(REPO_ROOT))


def seed_sha_index(ctx: Context, state: audit.StateStore) -> None:
    for row in state.latest.values():
        for f in row.files:
            ctx.sha_index.seed(f.sha256, f.local_path)


def ingest_manual(source_id: str, paths: list[str], tasks: list[SourceTask], state: audit.StateStore,
                  ctx: Optional[Context] = None, note: str = "") -> SourceAudit:
    """Register manually supplied, consented media for a source without any web request."""
    task = next((t for t in tasks if t.source_id == source_id or source_id in t.alias_source_ids), None)
    if task is None:
        raise SystemExit(f"unknown source_id {source_id}")
    ctx = ctx or Context(fetcher=None, sha_index=ShaIndex(REPO_ROOT))  # type: ignore[arg-type]
    seed_sha_index(ctx, state)
    prev = state.latest.get(task.source_id)
    acq = Acq(task, ctx, (prev.adapter if prev and prev.adapter else "manual") + "+manual")
    if prev:
        acq.files = list(prev.files)
        acq.text_path, acq.title, acq.author = prev.text_path, prev.title, prev.author
        acq.original_url = prev.original_url
    acq.dir.mkdir(parents=True, exist_ok=True)
    for p in paths:
        src = Path(p)
        if not src.is_file():
            raise SystemExit(f"not a file: {p}")
        dst = acq.dir / f"manual_{src.name}"
        if src.resolve() != dst.resolve():
            shutil.copy2(src, dst)
        acq.register_file(dst, "manual_supplied", origin_url=None)
    acq.note(f"manually supplied files ingested at {utcnow()} (no web request)" + (f": {note}" if note else ""))
    if prev and prev.notes:
        acq.note("previous: " + prev.notes[:600])
    row = acq.finish(access=prev.access_status if prev else "unknown",
                     source_kind=prev.source_kind if prev else "unknown")
    row = row.model_copy(update={"attempts": (prev.attempts if prev else 0) + 1})
    state.append(row)
    return row


def finalize(tasks, inv_stats, state: audit.StateStore, log=print, appendix: Optional[str] = None) -> dict:
    rows = audit.compact(tasks, state)
    cands = load_candidates()
    q = audit.build_manual_queue(rows, cands)
    cookies = sorted(p.name for p in COOKIE_DIR.glob("*.txt")) if COOKIE_DIR.is_dir() else []
    summary = audit.write_report(rows, cands, inv_stats,
                                 {"generated_at": utcnow(), "cookies": ", ".join(cookies) or "none",
                                  "appendix_md": appendix})
    log(f"wrote {audit.AUDIT_PATH.relative_to(REPO_ROOT)} ({len(rows)} rows), "
        f"{audit.MANUAL_QUEUE_PATH.relative_to(REPO_ROOT)} ({len(q)} rows), {audit.REPORT_PATH.relative_to(REPO_ROOT)}")
    return summary


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="wowbench.acquire", description="Phase A: full-corpus source acquisition")
    ap.add_argument("--all", action="store_true", help="process every deduped source (default)")
    ap.add_argument("--limit", type=int, default=None, help="process at most N selected sources")
    ap.add_argument("--resume", action="store_true", help="skip sources that already have a recorded attempt")
    ap.add_argument("--retry-failed", action="store_true", help="re-run sources whose last attempt failed")
    ap.add_argument("--retry-status", action="append", default=[], metavar="STATUS",
                    help="also re-run sources with this acquisition_status (repeatable)")
    ap.add_argument("--platform", action="append", default=[], help="restrict to platform key(s) (repeatable)")
    ap.add_argument("--source-id", action="append", default=[], help="restrict to source id(s) (repeatable)")
    ap.add_argument("--concurrency", type=int, default=6)
    ap.add_argument("--report-only", action="store_true", help="regenerate audit/queue/report from state; no network")
    ap.add_argument("--inventory-only", action="store_true", help="write data/inventory.md and exit")
    ap.add_argument("--ingest-manual", nargs="+", metavar=("SOURCE_ID", "FILE"),
                    help="register manually supplied media files for a source (no web request)")
    ap.add_argument("--quiet", action="store_true")
    return ap


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    log = (lambda s: None) if args.quiet else (lambda s: print(s, flush=True))
    tasks, inv_stats = build_inventory()
    write_inventory_md(tasks, inv_stats, DATA / "inventory.md")
    if args.inventory_only:
        log(f"inventory: {len(tasks)} deduped sources -> data/inventory.md")
        return 0
    state = audit.StateStore()
    if args.ingest_manual:
        if len(args.ingest_manual) < 2:
            raise SystemExit("--ingest-manual needs SOURCE_ID and at least one FILE")
        row = ingest_manual(args.ingest_manual[0], args.ingest_manual[1:], tasks, state)
        log(f"ingested {len(args.ingest_manual) - 1} file(s) for {row.source_id}: {row.acquisition_status}")
        finalize(tasks, inv_stats, state, log)
        return 0
    if args.report_only:
        finalize(tasks, inv_stats, state, log)
        return 0

    sel = tasks
    if args.platform:
        sel = [t for t in sel if t.platform in set(args.platform)]
    if args.source_id:
        want = set(args.source_id)
        sel = [t for t in sel if t.source_id in want]
    sel = [t for t in sel if audit.should_run(state.latest.get(t.source_id), resume=args.resume,
                                              retry_failed=args.retry_failed, retry_statuses=args.retry_status)]
    sel = interleave(sel)
    if args.limit is not None:
        sel = sel[: args.limit]
    log(f"inventory: {len(tasks)} deduped sources; selected {len(sel)} "
        f"(already recorded: {len(state.latest)}); concurrency={args.concurrency}")
    ctx = make_context()
    seed_sha_index(ctx, state)
    rc = 0
    try:
        run_batch(sel, ctx, state, concurrency=args.concurrency, log=log)
    except KeyboardInterrupt:
        rc = 130
    finally:
        ctx.fetcher.close()
        log(f"http requests this run: {ctx.fetcher.n_requests}; sha256 duplicate hits: {ctx.sha_index.dup_hits}")
        finalize(tasks, inv_stats, state, log)
    return rc


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
