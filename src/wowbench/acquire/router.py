"""Platform -> adapter routing. Adapters are functions ``acquire(task, ctx) -> SourceAudit``."""
from __future__ import annotations

from typing import Callable

from ..ingest import SourceTask, detect_platform
from ..schema import SourceAudit
from . import china_social, discourse, generic, github, hackernews, note, reddit, video_sites, x
from .base import Context

ADAPTERS: dict[str, Callable[[SourceTask, Context], SourceAudit]] = {
    "x": x.acquire,
    "reddit": reddit.acquire,
    "note": note.acquire,
    "linuxdo": discourse.acquire,
    "hackernews": hackernews.acquire,
    "github": github.acquire,
    "youtube": video_sites.acquire_youtube,
    "bilibili": video_sites.acquire_bilibili,
    "douyin": video_sites.acquire_douyin,
    "xiaohongshu": china_social.acquire_xiaohongshu,
    "weibo": china_social.acquire_weibo,
    "linkedin": china_social.acquire_linkedin,
    "web": generic.acquire,
}

ADAPTER_NAMES = {
    "x": "x_fxtwitter", "reddit": "reddit_arcticshift", "note": "note_api", "linuxdo": "discourse_json",
    "hackernews": "hn_firebase", "github": "github_raw", "youtube": "youtube_oembed",
    "bilibili": "bilibili_view_api", "douyin": "douyin", "xiaohongshu": "xiaohongshu_page",
    "weibo": "weibo_page_meta", "linkedin": "linkedin_og_meta", "web": "generic_html",
}


def route(url_or_task) -> str:
    """Platform key for a URL or SourceTask."""
    if isinstance(url_or_task, SourceTask):
        return url_or_task.platform
    return detect_platform(url_or_task)


def adapter_for(platform: str) -> Callable[[SourceTask, Context], SourceAudit]:
    return ADAPTERS.get(platform, generic.acquire)
