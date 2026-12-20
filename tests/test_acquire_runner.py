"""Offline tests: checkpoint/resume behaviour, error isolation, sha256 de-duplication, parsers."""
import json
import threading

import pytest

from wowbench import audit
from wowbench.acquire import base, runner
from wowbench.acquire.base import Acq, Context, ShaIndex
from wowbench.ingest import SourceTask
from wowbench.schema import MediaFile, SourceAudit


def _task(i, platform="web", cands=()):
    return SourceTask(source_id=f"S{i}", source_url=f"https://e.example/{i}", canonical_url=f"https://e.example/{i}",
                      platform=platform, candidate_ids=list(cands))


def _ctx(tmp_path):
    return Context(fetcher=None, sha_index=ShaIndex(tmp_path), media_root=tmp_path / "media" / "source", repo_root=tmp_path)


class FakeAdapter:
    def __init__(self, status_for=None, boom=()):
        self.calls, self.status_for, self.boom = [], status_for or {}, set(boom)
        self._lock = threading.Lock()

    def __call__(self, task, ctx):
        with self._lock:
            self.calls.append(task.source_id)
        if task.source_id in self.boom:
            raise RuntimeError("adapter blew up")
        st = self.status_for.get(task.source_id, "obtained")
        return SourceAudit(source_id=task.source_id, source_url=task.source_url, platform=task.platform,
                           access_status="viewable", acquisition_status=st, checked_at="2026-01-01T00:00:00Z")


def _select(tasks, state, **kw):
    return [t for t in tasks if audit.should_run(state.latest.get(t.source_id), resume=kw.get("resume", False),
                                                 retry_failed=kw.get("retry_failed", False),
                                                 retry_statuses=kw.get("retry_statuses", ()))]


def test_checkpoint_after_every_source_and_resume_skips_done(tmp_path):
    state = audit.StateStore(tmp_path / "state.jsonl")
    tasks = [_task(i) for i in range(6)]
    ad = FakeAdapter(status_for={"S2": "failed", "S3": "manual_required"}, boom={"S4"})
    runner.run_batch(tasks[:5], _ctx(tmp_path), state, concurrency=3, adapter=ad, log=lambda s: None)
    assert len((tmp_path / "state.jsonl").read_text().splitlines()) == 5      # one fsynced line per source
    assert state.latest["S4"].acquisition_status == "failed" and "adapter blew up" in state.latest["S4"].error
    assert all(state.latest[f"S{i}"].attempts == 1 for i in range(5))

    # a fresh process re-reads the checkpoint
    state2 = audit.StateStore(tmp_path / "state.jsonl")
    assert [t.source_id for t in _select(tasks, state2, resume=True)] == ["S5"]
    assert [t.source_id for t in _select(tasks, state2, retry_failed=True)] == ["S2", "S4", "S5"]
    assert [t.source_id for t in _select(tasks, state2, resume=True, retry_statuses=["manual_required"])] == ["S3", "S5"]
    assert len(_select(tasks, state2)) == 6                                     # no flags: everything

    ad2 = FakeAdapter()
    runner.run_batch(_select(tasks, state2, retry_failed=True), _ctx(tmp_path), state2, concurrency=2, adapter=ad2,
                     log=lambda s: None)
    assert sorted(ad2.calls) == ["S2", "S4", "S5"]                              # obtained S0/S1 never refetched
    assert state2.latest["S2"].attempts == 2 and state2.latest["S2"].acquisition_status == "obtained"
    assert state2.latest["S0"].attempts == 1


def test_obtained_is_never_rerun_under_retry_flags():
    row = SourceAudit(source_id="a", source_url="u", acquisition_status="obtained", attempts=1)
    assert not audit.should_run(row, resume=True, retry_failed=True, retry_statuses=["obtained"])
    assert audit.should_run(None, resume=True, retry_failed=False)


def test_state_tolerates_torn_last_line_and_compacts_in_inventory_order(tmp_path):
    p = tmp_path / "state.jsonl"
    state = audit.StateStore(p)
    tasks = [_task(0, cands=["WB-1"]), _task(1), _task(2)]
    runner.run_batch(tasks[:2], _ctx(tmp_path), state, concurrency=1, adapter=FakeAdapter(), log=lambda s: None)
    with open(p, "a") as f:
        f.write('{"source_id": "S9", "source_url": "trunc')      # simulated crash mid-write
    state = audit.StateStore(p)
    assert set(state.latest) == {"S0", "S1"}
    rows = audit.compact(tasks, state, tmp_path / "audit.jsonl")
    assert [r.source_id for r in rows] == ["S0", "S1", "S2"]
    assert rows[0].candidate_ids == ["WB-1"]                    # refreshed from inventory
    assert rows[2].acquisition_status == "not_attempted" and rows[2].attempts == 0
    on_disk = [json.loads(l) for l in (tmp_path / "audit.jsonl").read_text().splitlines()]
    assert len(on_disk) == 3 and {"source_id", "files", "acquisition_status", "checked_at"} <= set(on_disk[0])


def test_interleave_round_robins_platforms():
    ts = [_task(1, "a"), _task(2, "a"), _task(3, "a"), _task(4, "b"), _task(5, "c")]
    assert [t.source_id for t in runner.interleave(ts)] == ["S1", "S4", "S5", "S2", "S3"]


def test_sha_index_dedupes_across_and_within_sources(tmp_path):
    idx = ShaIndex(tmp_path)
    a = tmp_path / "media/source/A/x.bin"; b = tmp_path / "media/source/B/y.bin"; c = tmp_path / "media/source/A/z.bin"
    for p in (a, b, c):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"same-bytes" * 100)
    assert idx.register("h1", a) == ("media/source/A/x.bin", False)
    rel, dup = idx.register("h1", b)                       # other source: becomes a hard link, path kept
    assert dup and rel == "media/source/B/y.bin" and b.exists()
    assert b.stat().st_ino == a.stat().st_ino
    rel, dup = idx.register("h1", c)                       # same source dir: duplicate file removed
    assert dup and rel == "media/source/A/x.bin" and not c.exists()
    assert idx.dup_hits == 2


def test_acq_register_file_dedupes_and_finish_sets_status(tmp_path):
    ctx = _ctx(tmp_path)
    t = _task(1, cands=["WB-1"])
    acq = Acq(t, ctx, "test")
    acq.dir.mkdir(parents=True)
    p1 = acq.dir / "post_image_01.png"; p2 = acq.dir / "post_image_02.png"
    from PIL import Image
    Image.new("RGB", (320, 240), "red").save(p1)
    p2.write_bytes(p1.read_bytes())
    m1 = acq.register_file(p1, "post_image", origin_url="https://e/1.png")
    assert m1 and m1.media_type == "image" and (m1.width, m1.height) == (320, 240) and len(m1.sha256) == 64
    assert acq.register_file(p2, "post_image") is None and not p2.exists()   # same bytes, same source
    acq.add_ref("https://www.youtube.com/watch?v=abcdefghijk")
    row = acq.finish(access="viewable", source_kind="original")
    assert row.acquisition_status == "obtained" and len(row.files) == 1 and row.candidate_ids == ["WB-1"]
    assert base.parse_embedded_refs(row.notes) == ["https://www.youtube.com/watch?v=abcdefghijk"]
    # thumbnails alone are not "obtained"
    acq2 = Acq(_task(2), ctx, "test")
    acq2.files.append(MediaFile(local_path="x", sha256="0" * 64, bytes=1, media_type="image", role="thumbnail"))
    acq2.save_text("hello")
    assert acq2.finish(access="viewable").acquisition_status == "text_only_obtained"
    assert Acq(_task(3), ctx, "test").finish(access="viewable").acquisition_status == "no_media"


def test_manual_ingest_needs_no_network(tmp_path, monkeypatch):
    ctx = _ctx(tmp_path)
    state = audit.StateStore(tmp_path / "state.jsonl")
    t = _task(1, "youtube", cands=["WB-1"])
    state.append(SourceAudit(source_id="S1", source_url=t.source_url, platform="youtube", adapter="youtube_oembed",
                             access_status="viewable", acquisition_status="manual_required", attempts=1, title="T"))
    f = tmp_path / "clip.mp4"
    f.write_bytes(b"\x00" * 2048)
    row = runner.ingest_manual("S1", [str(f)], [t], state, ctx=ctx)
    assert row.acquisition_status == "obtained" and row.attempts == 2 and row.title == "T"
    assert row.files[0].role == "manual_supplied" and row.files[0].local_path == "media/source/S1/manual_clip.mp4"
    assert audit.StateStore(tmp_path / "state.jsonl").latest["S1"].acquisition_status == "obtained"


def test_manual_queue_sorted_by_candidates_then_interest(tmp_path):
    rows = [
        SourceAudit(source_id="a", source_url="u1", platform="youtube", acquisition_status="manual_required", candidate_ids=["c1"], error="e"),
        SourceAudit(source_id="b", source_url="u2", platform="youtube", acquisition_status="manual_required", candidate_ids=["c2", "c3"], error="e"),
        SourceAudit(source_id="c", source_url="u3", platform="web", acquisition_status="manual_required", error="e"),
        SourceAudit(source_id="d", source_url="u4", platform="youtube", acquisition_status="manual_required", candidate_ids=["c4"], error="e"),
        SourceAudit(source_id="e", source_url="u5", platform="x", acquisition_status="obtained"),
    ]
    cands = {"c1": {"id": "c1", "task": "t1", "interest_hypothesis": 2}, "c4": {"id": "c4", "task": "t4", "interest_hypothesis": 5}}
    q = audit.build_manual_queue(rows, cands, tmp_path / "q.jsonl")
    assert [d["source_id"] for d in q] == ["b", "d", "a", "c"]
    assert all({"source_id", "url", "platform", "reason", "human_must_supply", "linked_candidate_ids"} <= set(d) for d in q)


def test_report_rates_have_denominators_and_exclude_thumbnails(tmp_path):
    def mf(role, mt="image", sha="1"):
        return MediaFile(local_path=f"media/source/x/{role}{sha}", sha256=sha * 64, bytes=1000, media_type=mt, role=role)
    rows = [
        SourceAudit(source_id="a", source_url="u", platform="x", access_status="viewable", acquisition_status="obtained",
                    candidate_ids=["c1"], attempts=1, files=[mf("post_video", "video", "1")], text_path="t"),
        SourceAudit(source_id="b", source_url="u", platform="youtube", access_status="viewable",
                    acquisition_status="manual_required", candidate_ids=["c2"], attempts=1, files=[mf("thumbnail", "image", "2")]),
        SourceAudit(source_id="c", source_url="u", platform="web", access_status="viewable", acquisition_status="obtained",
                    attempts=1, files=[mf("article_image", "image", "3"), mf("post_video", "video", "1")]),
        SourceAudit(source_id="d", source_url="u", platform="web"),
    ]
    s = audit.write_report(rows, {"c1": {"id": "c1", "task": "t"}, "c2": {"id": "c2", "task": "t"}}, path=tmp_path / "r.md")
    assert (s["sources"], s["attempted"], s["viewable"]) == (4, 3, 3)
    assert s["primary_media_sources"] == 2 and s["content_media_sources"] == 2 and s["any_file"] == 3
    assert s["unique_files"] == 3                       # the shared video is counted once
    assert s["candidates_primary"] == 1 and s["top_candidates"] == ["c1"]
    md = (tmp_path / "r.md").read_text()
    assert "3/4 (75.0%)" in md and "2/4 (50.0%)" in md and "1/2 (50.0%)" in md


def test_reattempt_never_downgrades_obtained_and_prunes_leftovers(tmp_path):
    ctx = _ctx(tmp_path)
    state = audit.StateStore(tmp_path / "state.jsonl")
    t = _task(1)
    d = ctx.media_root / "S1"
    d.mkdir(parents=True)
    (d / "post_video_01.mp4").write_bytes(b"v" * 100)
    (d / "stale_from_old_attempt.jpg").write_bytes(b"s" * 10)
    (d / "manual_keep.mp4").write_bytes(b"m" * 10)
    (d / "text.md").write_text("t")

    def good(task, c):
        return SourceAudit(source_id="S1", source_url="u", acquisition_status="obtained", access_status="viewable",
                           files=[MediaFile(local_path="media/source/S1/post_video_01.mp4", sha256="a" * 64, bytes=100,
                                            media_type="video", role="post_video")])
    runner.run_one(t, ctx, state, adapter=good)
    assert sorted(p.name for p in d.iterdir()) == ["manual_keep.mp4", "post_video_01.mp4", "text.md"]
    row = runner.run_one(t, ctx, state, adapter=FakeAdapter(status_for={"S1": "failed"}))
    assert row.acquisition_status == "obtained" and row.attempts == 2 and len(row.files) == 1
    assert "kept earlier result" in row.notes
