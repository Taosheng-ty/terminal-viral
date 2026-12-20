"""Media preparation for model requests: image loading/resizing, uniform frame sampling,
audio extraction, spectrogram + waveform rendering, video size capping.

Everything returns plain bytes plus a manifest dict describing exactly what was produced,
so evaluate.py can record it in Prediction.input_manifest.
"""
from __future__ import annotations

import io
import math
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Optional

import numpy as np

IMAGE_FORMATS = {"png": "png", "jpg": "jpeg", "jpeg": "jpeg", "gif": "gif", "webp": "webp"}
VIDEO_FORMATS = {"mp4": "mp4", "mov": "mov", "mkv": "mkv", "webm": "webm", "flv": "flv", "mpeg": "mpeg",
                 "mpg": "mpg", "wmv": "wmv", "3gp": "three_gp"}
AUDIO_FORMATS = {"wav": "wav", "mp3": "mp3", "flac": "flac", "ogg": "ogg", "aac": "aac", "m4a": "m4a", "opus": "opus"}
MAX_IMAGE_BYTES = 3_500_000      # Bedrock Converse rejects images above 3.75 MB


def ffmpeg_exe() -> str:
    import imageio_ffmpeg
    return imageio_ffmpeg.get_ffmpeg_exe()


def _run(args: list[str], timeout: int = 600) -> subprocess.CompletedProcess:
    return subprocess.run([ffmpeg_exe(), "-hide_banner", "-nostdin", *args], capture_output=True, timeout=timeout)


# ---------------------------------------------------------------- probing
def probe_media(path: Path) -> dict[str, Any]:
    """Duration / streams via `ffmpeg -i` (no ffprobe available)."""
    err = _run(["-i", str(path)]).stderr.decode("utf-8", "replace")
    info: dict[str, Any] = {"has_video": False, "has_audio": False, "duration_s": None}
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", err)
    if m:
        info["duration_s"] = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    for line in err.splitlines():
        if re.search(r"Stream #.*Video:", line) and "attached pic" not in line:
            info["has_video"] = True
            m2 = re.search(r"(\d{2,5})x(\d{2,5})", line)
            if m2:
                info["width"], info["height"] = int(m2.group(1)), int(m2.group(2))
            m3 = re.search(r"([\d.]+)\s*fps", line)
            if m3:
                info["fps"] = float(m3.group(1))
        if re.search(r"Stream #.*Audio:", line):
            info["has_audio"] = True
    return info


# ---------------------------------------------------------------- images
def _encode_image(img, prefer: str = "png", max_bytes: int = MAX_IMAGE_BYTES) -> tuple[bytes, str]:
    """PIL image -> bytes. PNG if it fits (lossless), else JPEG with decreasing quality."""
    if prefer == "png":
        buf = io.BytesIO()
        img.save(buf, "PNG", optimize=False)
        if buf.tell() <= max_bytes:
            return buf.getvalue(), "png"
    rgb = img.convert("RGB")
    for q in (92, 85, 75, 60):
        buf = io.BytesIO()
        rgb.save(buf, "JPEG", quality=q)
        if buf.tell() <= max_bytes:
            break
    return buf.getvalue(), "jpeg"


def _resize_long_side(img, long_side: Optional[int]):
    from PIL import Image
    w, h = img.size
    if long_side and max(w, h) > long_side:
        s = long_side / max(w, h)
        img = img.resize((max(1, round(w * s)), max(1, round(h * s))), Image.LANCZOS)
    return img


def load_image(path: Path, long_side: Optional[int] = 2048) -> tuple[bytes, str, dict[str, Any]]:
    """Return (bytes, fmt, manifest). The original file bytes are passed through untouched when the
    format is accepted, the long side is within `long_side`, and the file is small enough."""
    from PIL import Image
    raw = path.read_bytes()
    with Image.open(io.BytesIO(raw)) as im:
        im.load()
        w, h = im.size
        fmt = IMAGE_FORMATS.get((im.format or "").lower())
        animated = getattr(im, "n_frames", 1) > 1
        man: dict[str, Any] = {"orig_width": w, "orig_height": h, "orig_bytes": len(raw), "orig_format": im.format}
        if fmt and not animated and len(raw) <= MAX_IMAGE_BYTES and (not long_side or max(w, h) <= long_side):
            man.update(width=w, height=h, bytes=len(raw), format=fmt, resized=False, reencoded=False)
            return raw, fmt, man
        if im.mode not in ("RGB", "RGBA", "L"):
            im = im.convert("RGBA" if "A" in im.mode or im.mode == "P" else "RGB")
        out = _resize_long_side(im, long_side)
        data, ofmt = _encode_image(out, "png" if (im.format or "").upper() != "JPEG" else "jpeg")
        man.update(width=out.size[0], height=out.size[1], bytes=len(data), format=ofmt,
                   resized=out.size != (w, h), reencoded=True)
        if animated:
            man["note"] = "animated image: first frame only"
        return data, ofmt, man


# ---------------------------------------------------------------- frames
def frame_timestamps(duration_s: float, n: int) -> list[float]:
    """n timestamps at the midpoints of n equal segments (uniform, never exactly 0 or the end)."""
    return [(i + 0.5) * duration_s / n for i in range(n)]


def sample_frames(path: Path, n: int, long_side: int = 1024, jpeg_quality: int = 90) -> tuple[list[dict], dict]:
    """Uniformly sample up to n frames by decoding sequentially (exact, no seek drift).
    Returns ([{index, t, data, fmt, width, height, bytes}], info)."""
    import cv2
    cap = cv2.VideoCapture(str(path))
    if not cap.isOpened():
        raise IOError(f"cannot open video {path}")
    fps = cap.get(cv2.CAP_PROP_FPS) or 0.0
    total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
    if total <= 0 or fps <= 0:
        # count by decoding
        total = 0
        while cap.grab():
            total += 1
        cap.release()
        cap = cv2.VideoCapture(str(path))
        fps = fps or 25.0
    if total <= 0:
        cap.release()
        raise IOError(f"video has no decodable frames: {path}")
    n_eff = min(n, total)
    wanted = sorted({min(total - 1, int((i + 0.5) * total / n_eff)) for i in range(n_eff)})
    frames: list[dict] = []
    idx, wi = 0, 0
    ow = oh = None
    while wi < len(wanted):
        if not cap.grab():
            break
        if idx == wanted[wi]:
            ok, frame = cap.retrieve()
            if ok:
                oh, ow = frame.shape[:2]
                if max(ow, oh) > long_side:
                    s = long_side / max(ow, oh)
                    frame = cv2.resize(frame, (max(1, round(ow * s)), max(1, round(oh * s))), interpolation=cv2.INTER_AREA)
                ok2, buf = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, jpeg_quality])
                if ok2:
                    frames.append({"index": idx, "t": round(idx / fps, 3), "data": buf.tobytes(), "fmt": "jpeg",
                                   "width": frame.shape[1], "height": frame.shape[0], "bytes": len(buf)})
            wi += 1
        idx += 1
    cap.release()
    if not frames:
        raise IOError(f"could not decode any frame from {path}")
    info = {"fps": round(fps, 3), "total_frames": total, "duration_s": round(total / fps, 3),
            "orig_width": ow, "orig_height": oh, "n_requested": n, "n_sampled": len(frames),
            "sampling": "uniform_segment_midpoints", "long_side": long_side, "jpeg_quality": jpeg_quality}
    return frames, info


# ---------------------------------------------------------------- audio
def extract_audio(path: Path, sr: int = 16000) -> Optional[np.ndarray]:
    """Decode the first audio stream to mono float32 at `sr`. None when there is no audio."""
    p = _run(["-i", str(path), "-vn", "-ac", "1", "-ar", str(sr), "-f", "f32le", "-"])
    if p.returncode != 0 or len(p.stdout) < 4:
        return None
    return np.frombuffer(p.stdout[: len(p.stdout) // 4 * 4], dtype="<f4").copy()


def wav_bytes(samples: np.ndarray, sr: int) -> bytes:
    import soundfile as sf
    buf = io.BytesIO()
    sf.write(buf, samples, sr, format="WAV", subtype="PCM_16")
    return buf.getvalue()


def audio_for_native(path: Path, sr: int = 16000) -> tuple[bytes, str, dict]:
    """Audio bytes for a native audio block. wav/mp3/flac/ogg files pass through; anything else
    (including the audio track of a video) is decoded to 16-bit mono WAV."""
    ext = path.suffix.lower().lstrip(".")
    if ext in ("wav", "mp3", "flac", "ogg"):
        data = path.read_bytes()
        return data, AUDIO_FORMATS[ext], {"format": ext, "bytes": len(data), "transcoded": False}
    samples = extract_audio(path, sr)
    if samples is None:
        raise IOError(f"no audio stream in {path}")
    data = wav_bytes(samples, sr)
    return data, "wav", {"format": "wav", "bytes": len(data), "transcoded": True, "sample_rate": sr, "channels": 1,
                         "duration_s": round(len(samples) / sr, 3)}


def _mel_filterbank(sr: int, n_fft: int, n_mels: int, fmin: float, fmax: float) -> np.ndarray:
    def hz2mel(f): return 2595.0 * np.log10(1.0 + np.asarray(f) / 700.0)
    def mel2hz(m): return 700.0 * (10.0 ** (np.asarray(m) / 2595.0) - 1.0)
    mels = np.linspace(hz2mel(fmin), hz2mel(fmax), n_mels + 2)
    hz = mel2hz(mels)
    bins = np.fft.rfftfreq(n_fft, 1.0 / sr)
    fb = np.zeros((n_mels, len(bins)), dtype=np.float32)
    for i in range(n_mels):
        lo, ce, hi = hz[i], hz[i + 1], hz[i + 2]
        up = (bins - lo) / max(ce - lo, 1e-9)
        down = (hi - bins) / max(hi - ce, 1e-9)
        fb[i] = np.clip(np.minimum(up, down), 0, None)
    return fb, hz[1:-1]


def _nice_step(span: float, target_ticks: int = 10) -> float:
    raw = span / max(target_ticks, 1)
    for s in (0.05, 0.1, 0.2, 0.25, 0.5, 1, 2, 5, 10, 15, 30, 60, 120, 300, 600):
        if s >= raw:
            return s
    return 1200


def _draw_axes(plot, t0: float, t1: float, title: str, ylabels: list[tuple[float, str]]):
    """Wrap an RGB plot array (H, W, 3) with margins, a time axis (seconds) and y labels."""
    from PIL import Image, ImageDraw, ImageFont
    h, w = plot.shape[:2]
    ml, mr, mt, mb = 64, 16, 26, 34
    canvas = Image.new("RGB", (w + ml + mr, h + mt + mb), "white")
    canvas.paste(Image.fromarray(plot), (ml, mt))
    d = ImageDraw.Draw(canvas)
    try:
        font = ImageFont.load_default(size=13)
    except TypeError:
        font = ImageFont.load_default()
    d.rectangle([ml - 1, mt - 1, ml + w, mt + h], outline="black")
    d.text((ml, 5), title, fill="black", font=font)
    step = _nice_step(t1 - t0)
    k = math.ceil(t0 / step - 1e-9)
    while k * step <= t1 + 1e-9:
        t = k * step
        x = ml + (t - t0) / max(t1 - t0, 1e-9) * (w - 1)
        d.line([x, mt + h, x, mt + h + 5], fill="black")
        lab = f"{t:g}s"
        d.text((x - 3 * len(lab), mt + h + 8), lab, fill="black", font=font)
        k += 1
    for frac, lab in ylabels:      # frac: 0 = bottom, 1 = top
        y = mt + (1 - frac) * (h - 1)
        d.line([ml - 5, y, ml - 1, y], fill="black")
        d.text((4, y - 7), lab, fill="black", font=font)
    return canvas


def render_audio_images(samples: np.ndarray, sr: int, max_spectrograms: int = 4, seg_s: float = 30.0,
                        n_mels: int = 128, height: int = 384, max_width: int = 1600) -> tuple[list[dict], dict]:
    """Mel spectrogram image(s) with a labelled time axis plus one full-length waveform image.
    Returns ([{role, t0, t1, data, fmt, width, height, bytes}], info)."""
    import cv2
    dur = len(samples) / sr
    if len(samples) < 512:
        samples = np.pad(samples, (0, 512 - len(samples)))
    n_seg = max(1, min(max_spectrograms, math.ceil(dur / seg_s)))
    n_fft, hop = 1024, 160
    fmax = sr / 2
    fb, centers = _mel_filterbank(sr, n_fft, n_mels, 20.0, fmax)
    win = np.hanning(n_fft).astype(np.float32)
    pad = np.pad(samples.astype(np.float32), (n_fft // 2, n_fft // 2), mode="reflect")
    n_frames = 1 + (len(pad) - n_fft) // hop
    idx = np.arange(n_fft)[None, :] + hop * np.arange(n_frames)[:, None]
    spec = np.empty((n_frames, n_fft // 2 + 1), dtype=np.float32)
    for s in range(0, n_frames, 4096):   # chunked to bound memory
        spec[s:s + 4096] = np.abs(np.fft.rfft(pad[idx[s:s + 4096]] * win, axis=1)) ** 2
    mel_db = 10.0 * np.log10(np.maximum(spec @ fb.T, 1e-10))
    top = float(mel_db.max())
    mel_db = np.clip(mel_db, top - 80.0, top)
    norm = ((mel_db - (top - 80.0)) / 80.0 * 255.0).astype(np.uint8)      # (frames, mels)
    out: list[dict] = []
    ylabels = []
    for f in (100, 250, 500, 1000, 2000, 4000, 8000, 16000):
        if 20 < f < fmax:
            ylabels.append((float(np.interp(f, centers, np.linspace(0, 1, n_mels))), f"{f}Hz" if f < 1000 else f"{f // 1000}kHz"))
    for i in range(n_seg):
        t0, t1 = i * dur / n_seg, (i + 1) * dur / n_seg
        a, b = int(t0 * sr / hop), max(int(t0 * sr / hop) + 1, int(t1 * sr / hop))
        seg = norm[a:b].T[::-1]                                            # (mels, frames), low freq at bottom
        width = int(min(max_width, max(480, (t1 - t0) * 100)))
        img = cv2.resize(seg, (width, height), interpolation=cv2.INTER_AREA if seg.shape[1] > width else cv2.INTER_NEAREST)
        rgb = cv2.cvtColor(cv2.applyColorMap(img, cv2.COLORMAP_MAGMA), cv2.COLOR_BGR2RGB)
        canvas = _draw_axes(rgb, t0, t1, f"Mel spectrogram (log power, {n_mels} mel bands, 20 Hz-{fmax / 1000:g} kHz), "
                                         f"t = {t0:.2f}s to {t1:.2f}s", ylabels)
        data, fmt = _encode_image(canvas, "png")
        out.append({"role": "spectrogram", "t0": round(t0, 3), "t1": round(t1, 3), "data": data, "fmt": fmt,
                    "width": canvas.size[0], "height": canvas.size[1], "bytes": len(data)})
    # waveform: min/max envelope per pixel column
    width = int(min(max_width, max(480, dur * 100)))
    hh = 240
    plot = np.full((hh, width, 3), 255, np.uint8)
    peak = float(np.max(np.abs(samples))) or 1.0
    edges = np.linspace(0, len(samples), width + 1).astype(int)
    mid = hh // 2
    for x in range(width):
        chunk = samples[edges[x]:max(edges[x] + 1, edges[x + 1])]
        lo, hi = float(chunk.min()) / peak, float(chunk.max()) / peak
        plot[int(mid - hi * (mid - 2)):int(mid - lo * (mid - 2)) + 1, x] = (31, 78, 160)
    plot[mid, :, :] = np.minimum(plot[mid, :, :], 200)
    canvas = _draw_axes(plot, 0.0, dur, f"Waveform (amplitude normalised to peak {peak:.3f}), t = 0s to {dur:.2f}s",
                        [(0.0, "-1"), (0.5, "0"), (1.0, "+1")])
    data, fmt = _encode_image(canvas, "png")
    out.append({"role": "waveform", "t0": 0.0, "t1": round(dur, 3), "data": data, "fmt": fmt,
                "width": canvas.size[0], "height": canvas.size[1], "bytes": len(data)})
    info = {"sample_rate": sr, "duration_s": round(dur, 3), "n_spectrograms": n_seg, "n_fft": n_fft, "hop": hop,
            "n_mels": n_mels, "db_range": 80, "peak_amplitude": round(peak, 5)}
    return out, info


# ---------------------------------------------------------------- native video
def video_for_native(path: Path, max_bytes: int = 20_000_000, min_side: int = 0) -> tuple[bytes, str, dict]:
    """Video bytes for a native video block. Passed through when small enough and in an accepted
    container; otherwise re-encoded to H.264/AAC MP4 at a bitrate that fits `max_bytes`."""
    ext = path.suffix.lower().lstrip(".")
    size = path.stat().st_size
    info = probe_media(path) if (min_side or size > max_bytes or ext not in VIDEO_FORMATS) else {}
    short = min(info.get("width") or 10 ** 6, info.get("height") or 10 ** 6)
    upscale = bool(min_side) and short < min_side
    if ext in VIDEO_FORMATS and size <= max_bytes and not upscale:
        return path.read_bytes(), VIDEO_FORMATS[ext], {"format": ext, "bytes": size, "transcoded": False}
    dur = info.get("duration_s") or 60.0
    kbps = max(150, int(max_bytes * 8 * 0.9 / dur / 1000) - 96)
    if upscale:   # model requires a minimum resolution: upscale so the short side reaches min_side
        k = min_side / short
        vf = f"scale={2 * math.ceil(info['width'] * k / 2)}:{2 * math.ceil(info['height'] * k / 2)}:flags=lanczos"
    else:
        vf = "scale='min(1280,iw)':-2"
    with tempfile.TemporaryDirectory() as td:
        out = Path(td) / "v.mp4"
        p = _run(["-y", "-i", str(path), "-c:v", "libx264", "-preset", "medium", "-b:v", f"{kbps}k",
                  "-maxrate", f"{kbps}k", "-bufsize", f"{2 * kbps}k", "-vf", vf,
                  "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "96k", "-movflags", "+faststart", str(out)],
                 timeout=1800)
        if p.returncode != 0 or not out.exists():
            raise IOError(f"video transcode failed: {p.stderr.decode('utf-8', 'replace')[-300:]}")
        data = out.read_bytes()
    return data, "mp4", {"format": "mp4", "bytes": len(data), "transcoded": True, "orig_bytes": size,
                         "video_kbps": kbps, "video_filter": vf,
                         "reason": f"original {size} bytes / .{ext} / short side {short if info else '?'} px"}
