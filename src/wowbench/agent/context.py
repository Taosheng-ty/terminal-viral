"""Context management for long episodes: operates on the neutral history (see llm.py)."""
from __future__ import annotations

IMAGE_TOKEN_ESTIMATE = 1600
MAX_LIVE_IMAGE_BYTES = 12_000_000     # keep requests comfortably below provider payload limits
LEVELS = {  # level -> (images kept, chars kept for old tool outputs, recent tool/user turns left intact)
    1: (8, 3000, 6),
    2: (4, 800, 4),
    3: (1, 300, 2),
}
MAX_LEVEL = 3
_DROPPED_NOTE = "[image {path} was removed from the context to save space; view it again if you still need it]"


def _iter_images(history):
    """Yield (message, holder, img) oldest -> newest; holder is the dict owning the `images` list."""
    for m in history:
        if m["role"] == "user":
            for i in m.get("images", []):
                yield m, m, i
        elif m["role"] == "tool":
            for r in m["results"]:
                for i in r.get("images", []):
                    yield m, r, i


def live_images(history) -> int:
    return sum(1 for _, _, i in _iter_images(history) if i.live)


def estimate_tokens(system: str, history) -> int:
    chars = len(system or "")
    for m in history:
        if m["role"] == "user":
            chars += len(m.get("text") or "")
        elif m["role"] == "assistant":
            chars += len(m.get("text") or "")
            for tc in m.get("tool_calls", []):
                chars += len(tc.get("raw_args") or "") + 50
        else:
            chars += len(m.get("extra_text") or "")
            for r in m["results"]:
                chars += len(r.get("text") or "")
    return chars // 3 + IMAGE_TOKEN_ESTIMATE * live_images(history)


def keep_recent_images(history, keep: int, max_bytes: int = MAX_LIVE_IMAGE_BYTES) -> int:
    """Drop the oldest images so that at most `keep` (and at most max_bytes) stay live. Returns #dropped."""
    imgs = [(holder, i) for _, holder, i in _iter_images(history) if i.live]
    dropped, kept, size = 0, 0, 0
    for holder, img in reversed(imgs):
        if kept < keep and (size + len(img.data) <= max_bytes or kept == 0):
            kept += 1
            size += len(img.data)
            continue
        img.data = None
        note = _DROPPED_NOTE.format(path=img.path or "(image)")
        holder["text"] = ((holder.get("text") or "") + "\n" + note).strip()
        dropped += 1
    return dropped


def _clip(text: str, limit: int) -> str:
    if not text or len(text) <= limit:
        return text
    half = max(limit // 2, 50)
    return f"{text[:half]}\n[... {len(text) - 2 * half} characters removed from this old output to save context ...]\n{text[-half:]}"


def compact(history, level: int, *, drop_all_raw: bool = False) -> dict:
    """Shrink the history in place. The first user message (the task) is never touched."""
    keep_imgs, old_chars, recent = LEVELS[min(max(level, 1), MAX_LEVEL)]
    dropped = keep_recent_images(history, keep_imgs)
    turn_idx = [k for k, m in enumerate(history) if m["role"] in ("tool", "user") and k > 0]
    old = set(turn_idx[:-recent]) if len(turn_idx) > recent else set()
    cutoff = max(old) if old else -1
    clipped = 0
    for k, m in enumerate(history):
        if k == 0:
            continue
        is_old = k <= cutoff
        if m["role"] == "tool":
            for r in m["results"]:
                lim = old_chars if is_old else (4000 if level >= MAX_LEVEL else None)
                if lim and len(r.get("text") or "") > lim:
                    r["text"] = _clip(r["text"], lim)
                    clipped += 1
        elif m["role"] == "user":
            lim = old_chars if is_old else (4000 if level >= MAX_LEVEL else None)
            if lim and len(m.get("text") or "") > lim:
                m["text"] = _clip(m["text"], lim)
                clipped += 1
        elif m["role"] == "assistant":
            if (is_old or drop_all_raw) and m.get("raw"):
                m["raw"] = None      # rebuilt from text + tool_calls (drops replayed reasoning blocks)
            if is_old and level >= 2 and len(m.get("text") or "") > 2000:
                m["text"] = _clip(m["text"], 2000)
            if is_old and level >= 2:
                for tc in m.get("tool_calls", []):
                    a = tc.get("args")
                    if isinstance(a, dict) and isinstance(a.get("command"), str) and len(a["command"]) > 1500:
                        a["command"] = _clip(a["command"], 1500)
    return {"level": level, "images_dropped": dropped, "outputs_clipped": clipped}
