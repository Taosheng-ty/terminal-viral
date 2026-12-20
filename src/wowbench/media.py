"""ffmpeg / hashing helpers shared by acquisition (Phase A) and instance construction (Phase B).

There is no system ffmpeg/ffprobe on this machine, so we use the static binary shipped with
``imageio-ffmpeg`` and parse ``ffmpeg -i`` stderr for probing. Every transforming helper returns
the exact command it ran (``cmd``) so callers can store it as provenance, and also appends it to
``media/transform_log.jsonl``. Originals are never modified in place.
"""
from __future__ import annotations

import functools
import hashlib
import json
import mimetypes
import os
import re
import shlex
import subprocess
import time
from pathlib import Path
from typing import Optional

REPO_ROOT = Path(__file__).resolve().parents[2]
TRANSFORM_LOG = REPO_ROOT / "media" / "transform_log.jsonl"

VIDEO_EXT = {".mp4", ".webm", ".mov", ".mkv", ".m4v", ".avi", ".flv", ".ts"}
AUDIO_EXT = {".mp3", ".wav", ".m4a", ".aac", ".ogg", ".opus", ".flac"}
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".avif", ".tif", ".tiff", ".heic"}
DOC_EXT = {".pdf", ".docx", ".doc", ".pptx", ".xlsx", ".csv", ".epub"}
TEXT_EXT = {".txt", ".md", ".json", ".html", ".htm", ".vtt", ".srt", ".xml"}


@functools.lru_cache(maxsize=1)
def ffmpeg_exe() -> str:
    import imageio_ffmpeg
    return imageio_ffmpeg.get_ffmpeg_exe()


def sha256_file(path: str | os.PathLike, chunk: int = 1 << 20) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(chunk)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def classify_media_type(path: str | os.PathLike, content_type: Optional[str] = None) -> str:
    """Return one of video|image|audio|document|text|other (the MediaFile.media_type enum)."""
    ext = Path(str(path)).suffix.lower()
    if ext in VIDEO_EXT:
        return "video"
    if ext in AUDIO_EXT:
        return "audio"
    if ext in IMAGE_EXT:
        return "image"
    if ext in DOC_EXT:
        return "document"
    if ext in TEXT_EXT:
        return "text"
    ct = (content_type or mimetypes.guess_type(str(path))[0] or "").split(";")[0].strip().lower()
    for prefix, kind in (("video/", "video"), ("audio/", "audio"), ("image/", "image"), ("text/", "text")):
        if ct.startswith(prefix):
            return kind
    if ct == "application/pdf":
        return "document"
    return "other"


_DUR_RE = re.compile(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)")
_VID_RE = re.compile(r"Stream #\d+:\d+.*?: Video: (\w+).*?[, ](\d{2,5})x(\d{2,5})")
_AUD_RE = re.compile(r"Stream #\d+:\d+.*?: Audio: (\w+)")
_FPS_RE = re.compile(r"(\d+(?:\.\d+)?) fps")


def parse_ffmpeg_info(stderr: str) -> dict:
    """Parse the banner ``ffmpeg -i`` prints. Pure function (unit-testable offline)."""
    out: dict = {"duration_seconds": None, "width": None, "height": None,
                 "has_video": False, "has_audio": False, "vcodec": None, "acodec": None, "fps": None}
    m = _DUR_RE.search(stderr)
    if m:
        out["duration_seconds"] = round(int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3)), 3)
    m = _VID_RE.search(stderr)
    if m:
        out.update(has_video=True, vcodec=m.group(1), width=int(m.group(2)), height=int(m.group(3)))
        f = _FPS_RE.search(stderr[m.start():])
        if f:
            out["fps"] = float(f.group(1))
    m = _AUD_RE.search(stderr)
    if m:
        out.update(has_audio=True, acodec=m.group(1))
    return out


def probe(path: str | os.PathLike) -> dict:
    """Probe a local media file. Returns media_type, duration_seconds, width, height,
    has_video, has_audio (None where not applicable / unknown). Never raises."""
    path = str(path)
    kind = classify_media_type(path)
    info: dict = {"media_type": kind, "duration_seconds": None, "width": None, "height": None,
                  "has_video": None, "has_audio": None}
    try:
        if kind == "image":
            try:
                from PIL import Image
                with Image.open(path) as im:
                    info["width"], info["height"] = im.size
                return info
            except Exception:
                pass  # fall through to ffmpeg (avif/heic etc.)
        if kind in ("video", "audio", "image", "other"):
            p = subprocess.run([ffmpeg_exe(), "-hide_banner", "-i", path],
                               capture_output=True, text=True, errors="replace", timeout=60)
            parsed = parse_ffmpeg_info(p.stderr)
            if kind == "image":
                parsed["duration_seconds"] = None
            if kind == "other":
                if parsed["has_video"] and parsed["duration_seconds"]:
                    info["media_type"] = "video"
                elif parsed["has_audio"]:
                    info["media_type"] = "audio"
                else:
                    return info
            info.update({k: parsed[k] for k in ("duration_seconds", "width", "height", "has_video", "has_audio")})
    except Exception as e:  # pragma: no cover - defensive
        info["probe_error"] = f"{type(e).__name__}: {e}"
    return info


def _run(cmd: list[str], op: str, src, dst, timeout: int = 1800) -> dict:
    p = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=timeout)
    rec = {"op": op, "cmd": shlex.join(cmd), "src": str(src), "dst": str(dst),
           "returncode": p.returncode, "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    try:
        TRANSFORM_LOG.parent.mkdir(parents=True, exist_ok=True)
        with open(TRANSFORM_LOG, "a") as f:
            f.write(json.dumps(rec) + "\n")
    except OSError:
        pass
    if p.returncode != 0:
        rec["stderr_tail"] = p.stderr[-800:]
    return rec


def clip(src, dst, start_s: float, end_s: float, reencode: bool = True, keep_audio: bool = True) -> dict:
    """Cut [start_s, end_s) from src into dst. Re-encodes by default for frame-accurate cuts."""
    Path(dst).parent.mkdir(parents=True, exist_ok=True)
    cmd = [ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-y", "-ss", f"{start_s:.3f}", "-to", f"{end_s:.3f}", "-i", str(src)]
    if reencode:
        cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p"]
        cmd += (["-c:a", "aac", "-b:a", "160k"] if keep_audio else ["-an"])
    else:
        cmd += ["-c", "copy"] + ([] if keep_audio else ["-an"])
    cmd += ["-movflags", "+faststart", str(dst)]
    return _run(cmd, "clip", src, dst)


def extract_audio(src, dst, sample_rate: int = 16000, mono: bool = True,
                  start_s: Optional[float] = None, end_s: Optional[float] = None) -> dict:
    """Extract the audio track to dst (codec chosen by extension; .wav -> pcm_s16le)."""
    Path(dst).parent.mkdir(parents=True, exist_ok=True)
    cmd = [ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-y"]
    if start_s is not None:
        cmd += ["-ss", f"{start_s:.3f}"]
    if end_s is not None:
        cmd += ["-to", f"{end_s:.3f}"]
    cmd += ["-i", str(src), "-vn", "-ar", str(sample_rate)]
    if mono:
        cmd += ["-ac", "1"]
    if str(dst).lower().endswith(".wav"):
        cmd += ["-c:a", "pcm_s16le"]
    cmd.append(str(dst))
    return _run(cmd, "extract_audio", src, dst)


def sample_frames(src, out_dir, fps: Optional[float] = None, n: Optional[int] = None,
                  start_s: Optional[float] = None, end_s: Optional[float] = None,
                  max_side: Optional[int] = None, ext: str = "jpg") -> dict:
    """Sample frames either at a fixed ``fps`` or ``n`` frames uniformly spread over the
    (optionally trimmed) duration. Result includes ``frames`` (sorted paths) and ``cmd``."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    if (fps is None) == (n is None):
        raise ValueError("pass exactly one of fps / n")
    if n is not None:
        dur = probe(src).get("duration_seconds") or 0.0
        s = start_s or 0.0
        e = end_s if end_s is not None else dur
        span = max(e - s, 1e-3)
        fps = n / span
    cmd = [ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-y"]
    if start_s is not None:
        cmd += ["-ss", f"{start_s:.3f}"]
    if end_s is not None:
        cmd += ["-to", f"{end_s:.3f}"]
    vf = [f"fps={fps:.6f}"]
    if max_side:
        vf.append(f"scale='if(gt(iw,ih),min({max_side},iw),-2)':'if(gt(iw,ih),-2,min({max_side},ih))'")
    cmd += ["-i", str(src), "-vf", ",".join(vf), "-q:v", "2"]
    if n is not None:
        cmd += ["-frames:v", str(n)]
    cmd.append(str(out_dir / f"frame_%05d.{ext}"))
    rec = _run(cmd, "sample_frames", src, out_dir)
    rec["frames"] = sorted(str(p) for p in out_dir.glob(f"frame_*.{ext}"))
    rec["fps"] = fps
    return rec


def merge_av(video, audio, dst) -> dict:
    """Mux a video-only and an audio-only stream (e.g. Reddit DASH) without re-encoding."""
    Path(dst).parent.mkdir(parents=True, exist_ok=True)
    cmd = [ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-y", "-i", str(video), "-i", str(audio),
           "-map", "0:v:0", "-map", "1:a:0", "-c", "copy", "-movflags", "+faststart", str(dst)]
    return _run(cmd, "merge_av", video, dst)
