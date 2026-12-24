"""Register public supplement media fetched by scripts/fetch_supplement.py through the
manual-ingest path (no web requests), so hashes and the source audit stay consistent.
Usage: python scripts/ingest_supplement.py PLAN.json
PLAN.json: {"<SOURCE_ID>": {"files": ["/tmp/wb_fetch/<SOURCE_ID>/<file>", ...], "note": "..."}}"""
import json, sys
from wowbench.acquire.runner import build_inventory, ingest_manual, finalize, REPO_ROOT
from wowbench.acquire.base import Context, ShaIndex
from wowbench import audit

plan = json.load(open(sys.argv[1]))
tasks, inv = build_inventory()
state = audit.StateStore()
ctx = Context(fetcher=None, sha_index=ShaIndex(REPO_ROOT))
n_src = n_files = 0
for sid, item in sorted(plan.items()):
    prev = state.latest.get(sid)
    before = len(prev.files) if prev else 0
    try:
        row = ingest_manual(sid, item["files"], tasks, state, ctx=ctx, note=item.get("note", ""))
    except SystemExit as e:
        print(f"SKIP {sid}: {e}", flush=True)
        continue
    n_src += 1; n_files += len(item["files"])
    print(f"{sid}: +{len(item['files'])} files offered, {before} -> {len(row.files)} registered, "
          f"status {row.acquisition_status}", flush=True)
finalize(tasks, inv, state, print)
print(f"done: {n_src} sources, {n_files} files")
