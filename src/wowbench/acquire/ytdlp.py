"""Thin yt-dlp wrapper (subprocess). Used anonymously for platforms where that is the normal
public path (X), and with owner-supplied cookies from secrets/cookies/ where a login is needed.
Cookie file paths are passed to yt-dlp but their contents are never read, logged or echoed."""
from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Optional

from ..media import ffmpeg_exe

DENO_DIR = os.path.expanduser(os.environ.get("DENO_DIR", "~/.deno/bin"))
MAX_FILESIZE = "500M"


def _env() -> dict:
    env = dict(os.environ)
    if os.path.isdir(DENO_DIR) and DENO_DIR not in env.get("PATH", ""):
        env["PATH"] = DENO_DIR + os.pathsep + env.get("PATH", "")
    return env


def build_cmd(url: str, out_dir: Path, stem: str = "video", cookies: Optional[Path] = None,
              subs: bool = True, max_height: int = 1080) -> list[str]:
    cmd = [sys.executable, "-m", "yt_dlp", "--no-playlist", "--no-progress", "--no-warnings",
           "--ffmpeg-location", ffmpeg_exe(), "--max-filesize", MAX_FILESIZE,
           "--retries", "2", "--socket-timeout", "30", "--sleep-requests", "1",
           "-f", f"bv*[height<={max_height}]+ba/b[height<={max_height}]/b", "--merge-output-format", "mp4",
           "-o", str(out_dir / f"{stem}.%(ext)s")]
    if subs:
        cmd += ["--write-subs", "--write-auto-subs", "--sub-langs", "en.*,zh.*,ja.*", "--sub-format", "vtt/best"]
    if cookies:
        cmd += ["--cookies", str(cookies)]
    cmd.append(url)
    return cmd


def scrub(text: str) -> str:
    """Keep only the last ERROR line, never echo anything that could contain cookie data."""
    lines = [l.strip() for l in (text or "").splitlines() if l.strip()]
    errs = [l for l in lines if l.startswith("ERROR")]
    msg = (errs[-1] if errs else (lines[-1] if lines else "unknown yt-dlp failure"))
    return re.sub(r"\s+", " ", msg)[:400]


def download(url: str, out_dir: Path, stem: str = "video", cookies: Optional[Path] = None,
             subs: bool = True, timeout: int = 1800) -> tuple[list[Path], Optional[str], str]:
    """Returns (downloaded files, error or None, command string with cookie path redacted)."""
    out_dir.mkdir(parents=True, exist_ok=True)
    cmd = build_cmd(url, out_dir, stem, cookies, subs)
    shown = " ".join("<cookies>" if cookies and c == str(cookies) else c for c in cmd)
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=timeout, env=_env())
    except subprocess.TimeoutExpired:
        return [], f"yt-dlp timed out after {timeout}s", shown
    files = sorted(f for f in out_dir.glob(f"{stem}.*") if not f.name.endswith((".part", ".ytdl")))
    media = [f for f in files if f.suffix.lower() in (".mp4", ".webm", ".mkv", ".m4a", ".mp3")]
    if p.returncode != 0 and not media:
        return files, scrub(p.stderr or p.stdout), shown
    return files, None, shown


BOT_CHECK_MARKERS = ("Sign in to confirm", "not a bot", "HTTP Error 412", "HTTP Error 403", "Fresh cookies",
                     "login required", "Login required", "cookies")


def looks_blocked(err: str) -> bool:
    return any(m in (err or "") for m in BOT_CHECK_MARKERS)
