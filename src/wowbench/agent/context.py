"""Context management for long episodes: operates on the neutral history (see llm.py)."""
from __future__ import annotations

IMAGE_TOKEN_ESTIMATE = 1600           # when the pixel size is unknown
MAX_LIVE_IMAGE_BYTES = 12_000_000     # default byte budget; the episode passes a per-model value
LEVELS = {  # level -> (images kept, chars kept for old tool outputs, recent tool/user turns left intact)
    1: (8, 3000, 6),
    2: (4, 800, 4),
    3: (1, 300, 2),
}
MAX_LEVEL = 3
_DROPPED_NOTE = "[image {path} was removed from the context to save space; view it again if you still need it]"
_TOO_BIG_NOTE = ("[image {path} could not be sent: it is too large for this model's request size limit. View it again "
                 "(it will be compressed more), or view a smaller crop / pass a smaller max_side]")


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


def live_image_bytes(history) -> int:
    return sum(len(i.data) for _, _, i in _iter_images(history) if i.live)


def image_tokens(img) -> int:
    """Rough input-token cost of one image. Measured on Converse (2026-12): Claude about w*h/750 with a ceiling
    near 4.3k; GPT about w*h/820 for mid-size images and 12k for 4096x4096; so pixels/750 capped at 12k is a safe
    upper estimate for both. Without a known size, fall back to a typical value."""
    w, h = getattr(img, "width", 0), getattr(img, "height", 0)
    if not w or not h:
        return IMAGE_TOKEN_ESTIMATE
    return int(min(max(w * h / 750, 100), 12000))


def describe(history) -> list[dict]:
    """Compact structural summary of a request (no content), logged next to non-retryable API errors so that the
    cause can be found from the trajectory alone."""
    out = []
    for k, m in enumerate(history):
        d = {"i": k, "role": m["role"]}
        if m["role"] == "user":
            d["chars"] = len(m.get("text") or "")
            imgs = m.get("images", [])
        elif m["role"] == "assistant":
            d["chars"] = len(m.get("text") or "")
            d["tool_calls"] = [tc.get("name") for tc in m.get("tool_calls", [])]
            raw = (m.get("raw") or {}).get("converse")
            if raw is not None:
                d["raw_blocks"] = ["reasoning" if "reasoningContent" in b else next(iter(b), "?") for b in raw]
            elif m.get("raw"):
                d["raw"] = sorted(m["raw"])
            imgs = []
        else:
            d["chars"] = sum(len(r.get("text") or "") for r in m["results"]) + len(m.get("extra_text") or "")
            d["results"] = len(m["results"])
            imgs = [i for r in m["results"] for i in r.get("images", [])]
        live = [i for i in imgs if i.live]
        if imgs:
            d["images"] = [{"bytes": len(i.data), "fmt": i.fmt, "w": i.width, "h": i.height} for i in live]
            d["images_dropped"] = len(imgs) - len(live)
        out.append(d)
    return out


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
    return chars // 3 + sum(image_tokens(i) for _, _, i in _iter_images(history) if i.live)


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


def drop_newest_image(history) -> int:
    """Remove the most recent live image (it alone exceeds the provider's request size). Returns its byte size."""
    live = [(holder, i) for _, holder, i in _iter_images(history) if i.live]
    if not live:
        return 0
    holder, img = live[-1]
    n = len(img.data)
    img.data = None
    holder["text"] = ((holder.get("text") or "") + "\n" + _TOO_BIG_NOTE.format(path=img.path or "(image)")).strip()
    return n


def drop_reasoning(history) -> int:
    """Remove replayed reasoning blocks from the provider payloads of assistant turns. Returns #removed.

    Some models bind each reasoning block to the exact content that preceded it; once an earlier message is
    edited (an old image dropped), replaying the block is rejected ("bound to a different conversation").
    Text and tool calls are kept, so the conversation itself is unchanged."""
    removed = 0
    for m in history:
        raw = (m.get("raw") or {}).get("converse") if m["role"] == "assistant" else None
        if raw:
            kept = [b for b in raw if "reasoningContent" not in b]
            removed += len(raw) - len(kept)
            m["raw"]["converse"] = kept
            if not kept:
                m["raw"] = None
    return removed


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
