"""Offline tests: URL canonicalisation, platform routing, inventory de-duplication."""
import pytest

from wowbench.ingest import (build_inventory, canonicalize_url, detect_platform, reddit_ref, synth_source_id,
                             x_status_ref, youtube_id)
from wowbench.acquire import router


@pytest.mark.parametrize("raw,want", [
    ("https://youtu.be/TuoWDKsftJk?si=abc123", "https://www.youtube.com/watch?v=TuoWDKsftJk"),
    ("https://m.youtube.com/watch?v=TuoWDKsftJk&t=42s&feature=share", "https://www.youtube.com/watch?v=TuoWDKsftJk"),
    ("https://www.youtube.com/shorts/abcDEF_1234", "https://www.youtube.com/watch?v=abcDEF_1234"),
    ("https://www.youtube.com/embed/abcDEF_1234?start=3", "https://www.youtube.com/watch?v=abcDEF_1234"),
    ("https://nitter.cf/TrungTPhan/status/2131765118975549844", "https://x.com/TrungTPhan/status/2131765118975549844"),
    ("https://www.xitter.gq/TrungTPhan/status/2131568160235302977#m", "https://x.com/TrungTPhan/status/2131568160235302977"),
    ("https://teapawt.net/0xJeyx/status/2132220769186816042", "https://x.com/0xJeyx/status/2132220769186816042"),
    ("https://twitter.com/a_b/status/123456789012?s=20&t=xyz", "https://x.com/a_b/status/123456789012"),
    ("https://mobile.twitter.com/a_b/status/123456789012/photo/1", "https://x.com/a_b/status/123456789012"),
    ("https://msbrewwc.twstalker.com/anshuc/status/2096008086901113339", "https://x.com/anshuc/status/2096008086901113339"),
    ("https://www.nitter.cf/koffuxu/article/2133503609618972856", "https://x.com/koffuxu/status/2133503609618972856"),
    ("https://teapaw.org/willdepue/with_replies?cursor=DAAB", "https://x.com/willdepue"),
    ("https://www.sotwe.com/mcleavey?lang=en", "https://x.com/mcleavey"),
    ("https://old.reddit.com/r/OpenAI/comments/1k17hym/some_title/?utm_source=share", "https://www.reddit.com/comments/1k17hym"),
    ("https://www.reddit.com/r/OpenAI/comments/1k17hym", "https://www.reddit.com/comments/1k17hym"),
    ("https://ja.reddit.com/r/x/comments/1abcde/t/kzzz123/", "https://www.reddit.com/comments/1abcde/_/kzzz123"),
    ("https://redd.it/1k17hym", "https://www.reddit.com/comments/1k17hym"),
    ("https://www.bilibili.com/video/BV1N3UwzWEp2/?spm_id_from=333.1&vd_source=x", "https://www.bilibili.com/video/BV1N3UwzWEp2"),
    ("https://m.bilibili.com/video/BV1N3UwzWEp2", "https://www.bilibili.com/video/BV1N3UwzWEp2"),
    ("https://www.xiaohongshu.com/discovery/item/6b1ca4e4000000001203bacd?xsec_token=zz",
     "https://www.xiaohongshu.com/explore/6b1ca4e4000000001203bacd"),
    ("https://m.weibo.cn/2/detail/5376689362436322", "https://weibo.com/detail/5376689362436322"),
    ("https://weibo.com/2/detail/5376689362436322", "https://weibo.com/detail/5376689362436322"),
    ("https://note.com/m316jp2/n/n7c91cffd9ba7?hl=en", "https://note.com/m316jp2/n/n7c91cffd9ba7"),
    ("https://linux.do/t/topic/1632542?tl=zh_CN", "https://linux.do/t/topic/1632542"),
    ("https://linux.do/t/some-slug/1632542/1", "https://linux.do/t/topic/1632542"),
    ("https://news.ycombinator.com/item?id=43286873&p=2", "https://news.ycombinator.com/item?id=43286873"),
    ("https://github.com/MartinDelophy/awesome-gpt-6-astra?ref=peerlist", "https://github.com/MartinDelophy/awesome-gpt-6-astra"),
    ("http://www.Example.com/a/b/?utm_source=x&b=2&a=1&fbclid=zz#frag", "https://example.com/a/b?a=1&b=2"),
    ("https://m.yicai.com/news/103484142.html", "https://yicai.com/news/103484142.html"),
    ("https://www.douyin.com/video/7719915950799525034?modal_id=1", "https://www.douyin.com/video/7719915950799525034"),
])
def test_canonicalize(raw, want):
    assert canonicalize_url(raw) == want


def test_canonicalize_is_idempotent_and_keeps_meaningful_query():
    u = "https://example.com/watch?id=7&page=2"
    assert canonicalize_url(u) == u
    for raw in ("https://youtu.be/TuoWDKsftJk", "https://nitter.cf/a/status/123456789", "https://example.com/x/?utm_medium=a"):
        once = canonicalize_url(raw)
        assert canonicalize_url(once) == once


def test_ref_extractors():
    assert youtube_id("https://youtu.be/abc12345678") == "abc12345678"
    assert youtube_id("https://example.com/watch?v=abc") is None
    assert x_status_ref("https://x.com/i/status/2131765118975549844") == ("i", "2131765118975549844")
    assert x_status_ref("https://teapaw.org/saad_im5") is None
    assert x_status_ref("https://example.com/user/status/123456789") is None
    assert reddit_ref("https://www.reddit.com/r/a/comments/1ymxy7h/title/") == ("1ymxy7h", None)
    assert reddit_ref("https://www.reddit.com/r/a/") is None


@pytest.mark.parametrize("url,platform", [
    ("https://www.youtube.com/watch?v=TuoWDKsftJk", "youtube"), ("https://youtu.be/TuoWDKsftJk", "youtube"),
    ("https://nitter.gq/Synthexfr/status/2132522248095592728", "x"), ("https://x.com/a/status/123456789", "x"),
    ("https://www.sotwe.com/mcleavey?lang=en", "x"),
    ("https://www.reddit.com/r/a/comments/1ymxy7h/t/", "reddit"), ("https://ja.reddit.com/r/a/comments/1ymxy7h/", "reddit"),
    ("https://www.bilibili.com/video/BV1N3UwzWEp2/", "bilibili"), ("https://www.bilibili.com/opus/1072262972318941206", "bilibili"),
    ("https://www.douyin.com/video/7719915950799525034", "douyin"),
    ("https://www.xiaohongshu.com/explore/6b2043f9000000000901abdb", "xiaohongshu"), ("https://xhslink.com/o/7OYqHQCbwMl", "xiaohongshu"),
    ("https://m.weibo.cn/2/detail/5376689362436322", "weibo"), ("https://note.com/a/n/nb601c2877f93", "note"),
    ("https://linux.do/t/topic/1442043", "linuxdo"), ("https://news.ycombinator.com/item?id=1", "hackernews"),
    ("https://github.com/o/r/blob/main/x.md", "github"), ("https://www.linkedin.com/posts/x", "linkedin"),
    ("https://www.techradar.com/a", "web"), ("https://tonybaloney.github.io/posts/x.html", "web"),
    ("https://medium.com/@a/b", "web"),
])
def test_routing(url, platform):
    assert detect_platform(url) == platform
    assert router.route(url) == platform
    assert callable(router.adapter_for(platform))


def test_every_platform_has_adapter_and_unknown_falls_back_to_generic():
    from wowbench.ingest import PLATFORM_BY_HOST
    from wowbench.acquire import generic
    for _, p in PLATFORM_BY_HOST:
        assert p in router.ADAPTERS and p in router.ADAPTER_NAMES
    assert router.adapter_for("something-new") is generic.acquire


def _discovery():
    return {
        "X_v04_sources.jsonl": [
            {"source_id": "SRC-1", "url": "https://nitter.cf/U/status/111111111", "linked_case_ids": ["WB-1"], "title": "t"},
            {"url": "https://x.com/U/status/111111111", "linked_case_ids": ["WB-1"]},
            {"url": "https://note.com/a/n/n0123456789ab?hl=en", "linked_case_ids": ["WB-2"]},
            {"url": "https://note.com/a/n/n0123456789ab"},
            {"url": "https://youtu.be/abcdefghijk"},
            {"source_id": "SRC-9", "url": "https://teapaw.org/someone/with_replies"},
        ],
        "X_v04_cases.jsonl": [
            {"id": "WB-1", "source_url": "https://nitter.cf/U/status/111111111", "task": "a",
             "original_url_candidate": "https://x.com/U/status/111111111"},
            {"id": "WB-2", "source_url": "https://note.com/a/n/n0123456789ab?hl=en", "task": "b"},
            {"id": "WB-3", "source_url": "https://www.youtube.com/watch?v=abcdefghijk&t=1s", "task": "c"},
            {"id": "WB-4", "source_url": "https://only-in-cases.example/post/1", "task": "d"},
        ],
        "X_v02_xiaohongshu_leads.jsonl": [
            {"id": "XHS-1", "source_url": "https://www.xiaohongshu.com/explore/6b2043f9000000000901abdb",
             "evidence_url": "https://post.smzdm.com/p/a82w2qnl/"},
        ],
        "X_original_idea_backlog.jsonl": [{"idea": "no url"}],
    }


def test_inventory_dedupes_same_post_and_maps_candidates():
    tasks, stats = build_inventory(_discovery())
    by_canon = {t.canonical_url: t for t in tasks}
    assert len(tasks) == len(by_canon) == 7          # x, note, youtube, profile, only-in-cases, xhs, smzdm
    x = by_canon["https://x.com/U/status/111111111"]
    assert x.source_id == "SRC-1" and x.candidate_ids == ["WB-1"] and x.is_mirror_url
    assert x.original_url == "https://x.com/U/status/111111111"
    assert "https://x.com/U/status/111111111" in x.alias_urls
    n = by_canon["https://note.com/a/n/n0123456789ab"]
    assert n.candidate_ids == ["WB-2"] and len(n.alias_urls) == 1
    y = by_canon["https://www.youtube.com/watch?v=abcdefghijk"]
    assert y.candidate_ids == ["WB-3"] and y.source_id == synth_source_id(y.canonical_url)
    assert y.source_id.startswith("SRCX-")
    orphan = by_canon["https://only-in-cases.example/post/1"]
    assert orphan.source_id.startswith("SRCX-") and orphan.candidate_ids == ["WB-4"]
    assert stats["urls_without_source_record"] == 3   # orphan + 2 xhs lead URLs
    assert by_canon["https://post.smzdm.com/p/a82w2qnl"].candidate_ids == ["XHS-1"]
    assert stats["candidate_ids_unmapped"] == []
    assert len({t.source_id for t in tasks}) == len(tasks)


def test_synth_ids_are_stable():
    a, _ = build_inventory(_discovery())
    b, _ = build_inventory(_discovery())
    assert [t.source_id for t in a] == [t.source_id for t in b]
