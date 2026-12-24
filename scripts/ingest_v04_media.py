"""Merge the owner-supplied download folder (ViralBench_v04_media) into media/source via the
manual-ingest path (no web requests). Usage: python scripts/ingest_v04_media.py KEYMAP.json"""
import json, sys, csv
from pathlib import Path
from wowbench.acquire.runner import build_inventory, ingest_manual, finalize, seed_sha_index
from wowbench.acquire.base import Context, ShaIndex
from wowbench import audit
from wowbench.acquire.runner import REPO_ROOT

M = REPO_ROOT / "ViralBench_v04_media"
keymap = json.load(open(sys.argv[1]))
tasks, inv = build_inventory()
state = audit.StateStore()
ctx = Context(fetcher=None, sha_index=ShaIndex(REPO_ROOT))
notes = {r["key"]: r["note"] for r in csv.DictReader(open(M / "MANIFEST.csv"))}
IMG = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".avif"}
n_src = n_files = 0
for key, sid in sorted(keymap.items()):
    d = M / key
    prev = state.latest.get(sid)
    status = prev.acquisition_status if prev else "not_attempted"
    files = []
    for sub in ("video", "gallery", "chrome"):
        if (d / sub).is_dir():
            files += [p for p in sorted((d / sub).rglob("*")) if p.is_file() and p.stat().st_size > 1]
    if status != "obtained" and (d / "page_images").is_dir():
        files += [p for p in sorted((d / "page_images").iterdir())
                  if p.is_file() and p.suffix.lower() in IMG and p.stat().st_size >= 8000]
    if status not in ("obtained", "text_only_obtained") and (d / "page.html").is_file():
        files.append(d / "page.html")
    if not files:
        continue
    try:
        row = ingest_manual(sid, [str(p) for p in files], tasks, state, ctx=ctx,
                            note=f"owner-supplied download {key}" + (f" ({notes.get(key)})" if notes.get(key) else ""))
        n_src += 1; n_files += len(files)
        print(f"{key} -> {sid}: {len(files)} files, {status} -> {row.acquisition_status}", flush=True)
    except SystemExit as e:
        print(f"SKIP {key} -> {sid}: {e}", flush=True)
finalize(tasks, inv, state, print)
print(f"done: {n_src} sources, {n_files} files")
