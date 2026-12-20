"""Shared adapter plumbing: run context, per-source accumulator, sha256 de-duplication."""
from __future__ import annotations

import json
import os
import re
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from ..ingest import REPO_ROOT, SourceTask
from ..media import classify_media_type, probe, sha256_file
from ..schema import MediaFile, SourceAudit
from .http import Downloaded, FetchError, Fetcher

MEDIA_ROOT = REPO_ROOT / "media" / "source"
COOKIE_DIR = REPO_ROOT / "secrets" / "cookies"

# File roles. CONTENT roles are media that belong to the post/article itself and can plausibly
# be (or contain) the experiment input. CONTEXT roles are previews/branding and never count as
# acquired experiment media.
PRIMARY_ROLES = {"post_video", "post_image", "post_audio", "quoted_post_video", "quoted_post_image",
                 "embedded_post_video", "embedded_post_image", "linked_video", "linked_audio",
                 "linked_document", "downloaded_video", "manual_supplied", "article_video", "article_audio"}
ARTICLE_ROLES = {"article_image"}
CONTENT_ROLES = PRIMARY_ROLES | ARTICLE_ROLES
CONTEXT_ROLES = {"thumbnail", "cover", "og_image", "subtitle", "video_poster"}

MAX_IMAGES_PER_SOURCE = 30
MAX_VIDEOS_PER_SOURCE = 8
MIN_IMAGE_BYTES = 5 * 1024


def utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def cookie_file(platform: str) -> Optional[Path]:
    """Owner-supplied Netscape cookie file, if present. Contents are never read or logged here."""
    p = COOKIE_DIR / f"{platform}.txt"
    try:
        return p if p.is_file() and p.stat().st_size > 0 else None
    except OSError:
        return None


class ShaIndex:
    """sha256 -> first local path holding those bytes. Duplicate downloads in another source
    directory become hard links (no extra bytes on disk); duplicates inside one source are dropped."""

    def __init__(self, repo_root: Path = REPO_ROOT):
        self.repo_root = repo_root
        self._d: dict[str, str] = {}
        self._lock = threading.Lock()
        self.dup_hits = 0

    def seed(self, sha: str, rel_path: str) -> None:
        with self._lock:
            if (self.repo_root / rel_path).exists():
                self._d.setdefault(sha, rel_path)

    def register(self, sha: str, path: Path) -> tuple[str, bool]:
        """Returns (rel_path_to_use, was_duplicate). On duplicate ``path`` is replaced by a hard
        link to the first copy (or removed when it lives in the same directory)."""
        rel = str(path.relative_to(self.repo_root))
        with self._lock:
            first = self._d.get(sha)
            if first is None or not (self.repo_root / first).exists():
                self._d[sha] = rel
                return rel, False
            if first == rel:
                return rel, False
            self.dup_hits += 1
            first_abs = self.repo_root / first
            if first_abs.parent == path.parent:
                path.unlink(missing_ok=True)
                return first, True
            try:
                path.unlink(missing_ok=True)
                os.link(first_abs, path)
            except OSError:
                import shutil
                shutil.copy2(first_abs, path)
            return rel, True


@dataclass
class Context:
    fetcher: Fetcher
    sha_index: ShaIndex
    media_root: Path = MEDIA_ROOT
    repo_root: Path = REPO_ROOT
    flags: dict[str, Any] = field(default_factory=dict)   # cross-source adapter state (e.g. "yt-dlp blocked")
    lock: threading.Lock = field(default_factory=threading.Lock)


class Acq:
    """Accumulates everything learned about one source and renders the SourceAudit row."""

    def __init__(self, task: SourceTask, ctx: Context, adapter: str):
        self.task, self.ctx, self.adapter = task, ctx, adapter
        self.dir = ctx.media_root / task.source_id
        self.files: list[MediaFile] = []
        self.text_path: Optional[str] = None
        self.title: Optional[str] = task.title_hint
        self.author: Optional[str] = None
        self.original_url: Optional[str] = task.original_url
        self.embedded_refs: list[str] = []
        self.notes: list[str] = []
        self.media_errors: list[str] = []
        self._n = {"image": 0, "video": 0}
        self._seen_urls: set[str] = set()
        self.default_headers: Optional[dict] = None   # e.g. Referer of the hosting page (as a browser sends)

    # ------------------------------------------------------------------ files
    def rel(self, p: Path) -> str:
        return str(p.relative_to(self.ctx.repo_root))

    def register_file(self, path: Path, role: str, origin_url: Optional[str] = None,
                      sha: Optional[str] = None, content_type: str = "") -> Optional[MediaFile]:
        sha = sha or sha256_file(path)
        rel, dup = self.ctx.sha_index.register(sha, path)
        if dup and not path.exists():
            # same bytes already live in this source's directory under another name
            if any(f.sha256 == sha for f in self.files):
                return None
            path = self.ctx.repo_root / rel
        info = probe(path)
        mt = info["media_type"] if info["media_type"] != "other" else classify_media_type(path, content_type)
        mf = MediaFile(local_path=self.rel(path), sha256=sha, bytes=path.stat().st_size, media_type=mt,
                       duration_seconds=info.get("duration_seconds"), width=info.get("width"),
                       height=info.get("height"), origin_url=origin_url, role=role)
        self.files.append(mf)
        return mf

    def add_media(self, url: str, role: str, stem: Optional[str] = None, *, headers: Optional[dict] = None,
                  min_bytes: int = 0, min_side: int = 0) -> Optional[MediaFile]:
        """Download one media URL into this source's directory. Returns None (and records why)
        on failure, cap, duplicate or when the image is smaller than ``min_side`` pixels."""
        if not url or url in self._seen_urls:
            return None
        self._seen_urls.add(url)
        kind = "video" if role.endswith("video") else "image" if role.endswith("image") else "other"
        if kind == "image" and self._n["image"] >= MAX_IMAGES_PER_SOURCE:
            self._note_once(f"image cap {MAX_IMAGES_PER_SOURCE} reached; remaining images skipped")
            return None
        if kind == "video" and self._n["video"] >= MAX_VIDEOS_PER_SOURCE:
            self._note_once(f"video cap {MAX_VIDEOS_PER_SOURCE} reached; remaining videos skipped")
            return None
        if stem is None:
            stem = f"{role}_{sum(1 for f in self.files if f.role == role) + 1:02d}"
        if (self.dir / stem).with_suffix("").name in {Path(f.local_path).stem for f in self.files}:
            stem = f"{stem}_{len(self.files) + 1:02d}"
        try:
            d: Downloaded = self.ctx.fetcher.download(url, self.dir, stem, headers=headers or self.default_headers,
                                                      min_bytes=min_bytes)
        except FetchError as e:
            self.media_errors.append(f"{role}: {e} [{url[:160]}]")
            return None
        if d.path.suffix == ".svg":
            d.path.unlink(missing_ok=True)
            return None
        mf = self.register_file(d.path, role, origin_url=url, sha=d.sha256, content_type=d.content_type)
        if mf is None:
            return None
        if min_side and mf.media_type == "image" and mf.width and mf.height and min(mf.width, mf.height) < min_side:
            self.files.remove(mf)
            (self.ctx.repo_root / mf.local_path).unlink(missing_ok=True)
            return None
        if mf.media_type in self._n:
            self._n[mf.media_type] += 1
        return mf

    def _note_once(self, s: str) -> None:
        if s not in self.notes:
            self.notes.append(s)

    def note(self, s: str) -> None:
        self._note_once(s)

    def add_ref(self, url: str) -> None:
        if url and url not in self.embedded_refs:
            self.embedded_refs.append(url)

    # ------------------------------------------------------------------ text / metadata
    def save_text(self, text: str, name: str = "text.md") -> Optional[str]:
        text = (text or "").strip()
        if not text:
            return None
        self.dir.mkdir(parents=True, exist_ok=True)
        head = [f"<!-- source_id: {self.task.source_id} -->", f"<!-- source_url: {self.task.source_url} -->"]
        if self.title:
            head.append(f"<!-- title: {self.title.replace('--', '- -')} -->")
        if self.author:
            head.append(f"<!-- author: {self.author.replace('--', '- -')} -->")
        p = self.dir / name
        p.write_text("\n".join(head) + "\n\n" + text + "\n", encoding="utf-8")
        self.text_path = self.rel(p)
        return self.text_path

    def save_meta(self, obj: Any, name: str = "meta.json") -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        (self.dir / name).write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")

    # ------------------------------------------------------------------ result
    def has_content_media(self) -> bool:
        return any(f.role in CONTENT_ROLES for f in self.files)

    def finish(self, *, access: str, acquisition: Optional[str] = None, source_kind: str = "unknown",
               error: Optional[str] = None) -> SourceAudit:
        if acquisition is None:
            if self.has_content_media():
                acquisition = "obtained"
            elif self.text_path:
                acquisition = "text_only_obtained"
            else:
                acquisition = "no_media"
        notes = list(self.notes)
        if self.task.is_mirror_url:
            notes.append("discovery URL is a third-party X mirror; fetched from the original post instead")
        if self.task.alias_urls:
            notes.append("merged_urls=" + json.dumps(self.task.alias_urls, ensure_ascii=False))
        if self.task.alias_source_ids:
            notes.append("merged_source_ids=" + json.dumps(self.task.alias_source_ids))
        if self.embedded_refs:
            notes.append("embedded_refs=" + json.dumps(self.embedded_refs[:40], ensure_ascii=False))
        if self.media_errors:
            notes.append("media_errors=" + json.dumps(self.media_errors[:8], ensure_ascii=False))
        return SourceAudit(
            source_id=self.task.source_id, candidate_ids=list(self.task.candidate_ids),
            source_url=self.task.source_url, canonical_url=self.task.canonical_url,
            original_url=self.original_url, platform=self.task.platform, adapter=self.adapter,
            source_kind=source_kind, access_status=access, acquisition_status=acquisition,
            title=(self.title or None) and self.title.strip()[:500], author=self.author,
            text_path=self.text_path, files=self.files, error=error, checked_at=utcnow(),
            notes=" | ".join(notes))


_REFS_RE = re.compile(r"embedded_refs=(\[.*?\])(?: \| |$)")


def parse_embedded_refs(notes: str) -> list[str]:
    m = _REFS_RE.search(notes or "")
    if not m:
        return []
    try:
        return json.loads(m.group(1))
    except ValueError:
        return []
