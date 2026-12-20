"""`wowbench probe-models`: discover Bedrock / Mantle chat models and VERIFY capabilities with real calls.

Each capability check asks a question whose answer is only available through that input
(rendered text in an image / video, a spoken code in audio), so "supported" means the model
demonstrably perceived the content, not merely that the API accepted the block.

Outputs:
  configs/model_probe_results.json   raw per-test results
  configs/models.yaml                catalog generated from the results
"""
from __future__ import annotations

import concurrent.futures as cf
import datetime as dt
import json
import re
import subprocess
import time
from pathlib import Path
from typing import Any, Optional

import numpy as np

from .. import ROOT
from . import get_adapter
from .base import AdapterError, Part
from .media_prep import ffmpeg_exe

ASSETS = ROOT / "tests" / "fixtures" / "probe_assets"
RESULTS_PATH = ROOT / "configs" / "model_probe_results.json"
MODELS_YAML = ROOT / "configs" / "models.yaml"
REGION = "us-west-2"
PROBE_TOKENS = 6000
MAX_TOKEN_LADDER = [64000, 32000, 16000, 8192, 4096, 2048, 1000]
IMAGE_COUNTS = [2, 3, 5, 8, 20, 32, 64, 100]
RETRY_CAP_S = 420            # per call; raise with --retry-cap for models that are throttled for a long time

SKIP_PAT = re.compile(r"embed|rerank|stability\.|luma\.|sonic|titan|beacon-test|safeguard", re.I)
OPEN_PROVIDERS = {"qwen", "google", "mistral", "moonshot", "moonshotai", "zai", "deepseek", "minimax", "nvidia", "meta"}


# ------------------------------------------------------------------ assets
def ensure_assets() -> dict[str, Path]:
    """Create the small probe assets (generated test assets, not benchmark data)."""
    import cv2
    import soundfile as sf
    ASSETS.mkdir(parents=True, exist_ok=True)
    a = {"image": ASSETS / "text_zebra47.png", "shape": ASSETS / "shape_green_circle.png", "video": ASSETS / "text_mango82.mp4",
         "speech": ASSETS / "speech_739.wav", "beeps": ASSETS / "beeps_3.wav"}
    if not a["image"].exists():
        img = np.full((360, 640, 3), 245, np.uint8)
        cv2.putText(img, "ZEBRA 47", (110, 210), cv2.FONT_HERSHEY_SIMPLEX, 2.4, (20, 20, 20), 6)
        cv2.imwrite(str(a["image"]), img)
    if not a["shape"].exists():
        img = np.full((360, 640, 3), 255, np.uint8)
        cv2.circle(img, (320, 180), 120, (40, 170, 40), -1)          # one big green circle
        cv2.imwrite(str(a["shape"]), img)
    if not a["beeps"].exists():
        sr = 16000
        y = np.zeros(sr * 3, np.float32)
        for k in range(3):
            t = np.arange(int(0.3 * sr)) / sr
            y[int((0.4 + k * 0.9) * sr):][:len(t)] = 0.4 * np.sin(2 * np.pi * 880 * t)
        sf.write(str(a["beeps"]), y, sr)
    if not a["video"].exists():
        tmp = ASSETS / "_tmp.mp4"
        vw = cv2.VideoWriter(str(tmp), cv2.VideoWriter_fourcc(*"mp4v"), 10, (640, 360))
        for i in range(40):
            f = np.full((360, 640, 3), 255, np.uint8)
            cv2.putText(f, "MANGO 82", (120, 150), cv2.FONT_HERSHEY_SIMPLEX, 2.2, (0, 0, 0), 5)
            cv2.rectangle(f, (i * 14, 250), (i * 14 + 60, 310), (0, 0, 255), -1)
            vw.write(f)
        vw.release()
        audio = ["-i", str(a["speech"])] if a["speech"].exists() else []
        subprocess.run([ffmpeg_exe(), "-y", "-i", str(tmp), *audio, "-c:v", "libx264", "-pix_fmt", "yuv420p",
                        *(["-c:a", "aac"] if audio else []), str(a["video"])], capture_output=True, check=True)
        tmp.unlink()
    return a


def number_image(n: int) -> bytes:
    import cv2
    img = np.full((240, 400, 3), 245, np.uint8)
    cv2.putText(img, str(n), (90, 150), cv2.FONT_HERSHEY_SIMPLEX, 2.6, (20, 20, 20), 6)
    return cv2.imencode(".png", img)[1].tobytes()


# ------------------------------------------------------------------ release dates
def _base_id(model_id: str) -> str:
    """Comparable id: no region prefix, no version suffix, no -instruct (Mantle ids differ slightly from Bedrock ids)."""
    s = re.sub(r"^(us|global|eu|apac)\.", "", model_id)
    s = re.sub(r"(-v\d+)?(:\d+)?$", "", s)
    s = re.sub(r"-(instruct|\d+)$", "", s) if s.startswith(("qwen.", "openai.gpt-oss")) else s
    return s.replace("moonshotai.", "moonshot.")


def fetch_release_dates() -> dict[str, dict]:
    """{comparable id: {"date": YYYY-MM-DD, "source": ...}} from Bedrock modelLifecycle.startOfLifeTime, plus
    the Mantle `created` timestamp for models that only exist on Mantle."""
    out: dict[str, dict] = {}
    try:
        import boto3
        for m in boto3.client("bedrock", region_name=REGION).list_foundation_models()["modelSummaries"]:
            st = (m.get("modelLifecycle") or {}).get("startOfLifeTime")
            if st:
                out[_base_id(m["modelId"])] = {"date": st.strftime("%Y-%m-%d"), "source": "bedrock modelLifecycle.startOfLifeTime"}
    except Exception as e:  # noqa: BLE001
        print(f"[probe] release dates: list-foundation-models failed: {e}")
    try:
        import httpx
        from .mantle import get_token
        r = httpx.get(f"https://bedrock-mantle.{REGION}.api.aws/v1/models",
                      headers={"Authorization": f"Bearer {get_token(REGION)}"}, timeout=60)
        for m in r.json().get("data", []):
            if m.get("created"):
                out.setdefault(_base_id(m["id"]), {
                    "date": dt.datetime.fromtimestamp(int(m["created"]), dt.timezone.utc).strftime("%Y-%m-%d"),
                    "source": "mantle /v1/models created"})
    except Exception as e:  # noqa: BLE001
        print(f"[probe] release dates: Mantle model list failed: {e}")
    return out


# ------------------------------------------------------------------ discovery
def short_key(model_id: str) -> str:
    s = re.sub(r"^(us|global|eu|apac)\.", "", model_id)
    prov = s.split(".", 1)[0]
    s = s.split(".", 1)[1] if "." in s else s
    s = re.sub(r"(-v\d+)?(:\d+)$", "", s)
    if prov in ("deepseek", "sfai"):
        return f"{prov}-{s}"            # deepseek ids are bare versions (v3, v3.2, r1)
    s = re.sub(r"-v\d+$", "", s)
    s = re.sub(r"-(20\d{6})$", "", s)
    s = re.sub(r"-preview$", "", s)
    s = re.sub(r"^(gpt-oss-\d+b)-1$", r"\1", s)
    return s


def family_of(model_id: str) -> str:
    s = re.sub(r"^(us|global|eu|apac)\.", "", model_id)
    prov = s.split(".", 1)[0]
    if prov == "anthropic":
        return "claude"
    if prov == "openai":
        return "open" if "gpt-oss" in s else "gpt"
    if prov == "amazon":
        return "amazon"
    if prov in OPEN_PROVIDERS:
        return "open"
    return "other"


def discover() -> list[dict]:
    """Candidate chat models: Converse (inference profile preferred) and Mantle."""
    import boto3
    b = boto3.client("bedrock", region_name=REGION)
    fms = b.list_foundation_models()["modelSummaries"]
    profiles, kw = [], {}
    while True:
        r = b.list_inference_profiles(maxResults=100, **kw)
        profiles += r["inferenceProfileSummaries"]
        if not r.get("nextToken"):
            break
        kw = {"nextToken": r["nextToken"]}
    pids = {p["inferenceProfileId"] for p in profiles}
    cands: dict[str, dict] = {}
    seen_base = set()
    for m in fms:
        mid = m["modelId"]
        if "TEXT" not in m.get("outputModalities", []) or SKIP_PAT.search(mid) or re.search(r":\d+:\d*k?$|:\d+k$", mid):
            continue
        types = m.get("inferenceTypesSupported", [])
        if "us." + mid in pids:
            call_id = "us." + mid
        elif "global." + mid in pids:
            call_id = "global." + mid
        elif "ON_DEMAND" in types:
            call_id = mid
        else:
            continue
        seen_base.add(mid)
        api = "pegasus_invoke" if "pegasus" in mid else "converse"
        cands[short_key(mid)] = {"api": api, "model_id": call_id, "family": family_of(mid), "region": REGION,
                                 "listed_modalities": [x.lower() for x in m.get("inputModalities", []) if x != "TEXT"],
                                 "lifecycle": m.get("modelLifecycle", {}).get("status")}
    for pid in sorted(pids):       # profiles whose base model is not in list-foundation-models
        base = re.sub(r"^(us|global)\.", "", pid)
        if base in seen_base or SKIP_PAT.search(pid) or (pid.startswith("global.") and "us." + base in pids):
            continue
        cands.setdefault(short_key(pid), {"api": "converse", "model_id": pid, "family": family_of(pid),
                                          "region": REGION, "listed_modalities": [], "lifecycle": "PROFILE_ONLY"})
    # Mantle
    try:
        import httpx
        from .mantle import get_token
        r = httpx.get(f"https://bedrock-mantle.{REGION}.api.aws/v1/models",
                      headers={"Authorization": f"Bearer {get_token(REGION)}"}, timeout=60)
        for m in r.json().get("data", []):
            mid = m["id"]
            if SKIP_PAT.search(mid) or re.search(r"-20\d\d-\d\d-\d\d$", mid):
                continue
            fam = family_of(mid)
            key = short_key(mid) + "-mantle"
            if fam == "gpt":
                for api, suffix in (("mantle_responses", "-mantle"), ("mantle_chat", "-mantle-chat")):
                    cands[short_key(mid) + suffix] = {"api": api, "model_id": mid, "family": fam, "region": REGION,
                                                      "base_path": "/openai/v1", "max_tokens_param": "max_completion_tokens",
                                                      "listed_modalities": [], "lifecycle": m.get("status")}
            elif fam == "claude":
                continue    # Claude on Mantle is the Anthropic Messages route; Converse covers it
            else:
                cands[key] = {"api": "mantle_chat", "model_id": mid, "family": fam, "region": REGION,
                              "base_path": "/v1", "listed_modalities": [], "lifecycle": m.get("status")}
    except Exception as e:  # noqa: BLE001
        print(f"[probe] Mantle discovery failed: {e}")
    return [{"model_key": k, **v} for k, v in sorted(cands.items())]


# ------------------------------------------------------------------ probing
SPOKEN_739 = re.compile(r"7\D{0,3}3\D{0,3}9|seven\W+(hundred\W+)?(and\W+)?(three|thirty)\W*nine")


def _seen(text: str, word: str, min_ratio: float = 75.0) -> bool:
    """Lenient content check: the model evidently perceived the rendered `word` (small OCR slips such as
    'ZE BRA' still prove that the input reached the model; the accompanying number is not required)."""
    from rapidfuzz import fuzz
    sq = re.sub(r"[^A-Z0-9]", "", (text or "").upper())
    return bool(sq) and fuzz.partial_ratio(word.upper(), sq) >= min_ratio


def _heard(text: str) -> bool:
    """The clip says "seven hundred thirty nine ... seven, three, nine". A near miss such as 737 still proves
    that the model heard the audio, which is all the modality check needs."""
    low = (text or "").lower()
    if SPOKEN_739.search(low):
        return True
    for m in re.findall(r"\b\d{3}\b", low):
        if sum(a == b for a, b in zip(m, "739")) >= 2:
            return True
    return "seven hundred" in low


def _retry_check(run, verify, tries: int = 3) -> dict:
    """Run a content check up to `tries` times: one sloppy answer must not remove a modality from the catalog."""
    res: dict = {}
    for k in range(tries):
        res = run()
        res["verified"] = bool(res["ok"] and verify(res))
        res["attempts"] = k + 1
        if res["verified"] or not res["ok"]:
            break
    return res


def _try(cfg: dict, system: Optional[str], parts: list[Part], tools=None, **over) -> dict:
    c = {**cfg, "max_output_tokens": min(PROBE_TOKENS, int(cfg.get("_max_ok", PROBE_TOKENS))), "retry_cap_s": RETRY_CAP_S, "timeout_s": 300, "max_transient_attempts": 3,
         "concurrency": 2, **over}
    t0 = time.time()
    try:
        r = get_adapter(c).generate(system, parts, c, tools=tools)
        return {"ok": True, "text": (r.text or "")[:500], "has_reasoning": bool(r.reasoning) or bool(
            r.usage.get("redacted_reasoning_blocks")) or bool((r.usage.get("output_tokens_details") or {}).get("reasoning_tokens"))
            or bool((r.usage.get("completion_tokens_details") or {}).get("reasoning_tokens")),
            "stop_reason": r.stop_reason, "tool_calls": r.tool_calls, "usage": {k: v for k, v in r.usage.items() if isinstance(v, (int, float))},
            "latency_s": round(time.time() - t0, 2)}
    except AdapterError as e:
        return {"ok": False, "error": f"{type(e).__name__}: {str(e)[:400]}", "latency_s": round(time.time() - t0, 2)}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"{type(e).__name__}: {str(e)[:400]}", "latency_s": round(time.time() - t0, 2)}


def reasoning_candidates(cand: dict) -> list[dict]:
    fam, api, mid = cand["family"], cand["api"], cand["model_id"]
    if api == "converse":
        if fam == "claude":
            return [{"additional_model_request_fields": {"thinking": {"type": "adaptive", "display": "summarized"},
                                                         "output_config": {"effort": "high"}}},   # visible thinking summary
                    {"additional_model_request_fields": {"thinking": {"type": "adaptive"}, "output_config": {"effort": "high"}}},
                    {"additional_model_request_fields": {"thinking": {"type": "enabled", "budget_tokens": 16000}}}]
        if fam == "gpt":
            return [{"additional_model_request_fields": {"reasoning": {"effort": "high"}}},
                    {"additional_model_request_fields": {"reasoning_effort": "high"}}]
        if "nova-2" in mid:
            return [{"additional_model_request_fields": {"reasoningConfig": {"type": "enabled", "maxReasoningEffort": "high"}}, "omit_max_tokens": True},
                    {"additional_model_request_fields": {"reasoningConfig": {"type": "enabled", "maxReasoningEffort": "medium"}}}]
        if "grok" in mid:
            return [{"additional_model_request_fields": {"reasoning": {"effort": "high"}}},
                    {"additional_model_request_fields": {"reasoning_effort": "high"}}]
        return []
    if api == "mantle_responses":
        return [{"effort": "high", "summary": "auto"}, {"effort": "high"}]
    if api == "mantle_chat" and (fam == "gpt" or "gpt-oss" in mid):
        return [{"effort": "high"}]
    return []


def probe_one(cand: dict, assets: dict[str, Path]) -> dict:
    """Probe one candidate. Mantle models that /v1 chat completions rejects or never answers (Gemma 4, Grok, ...)
    are retried on the route that does serve them: the Responses API under /openai/v1."""
    out = _probe_one(cand, assets)
    if cand["api"] == "mantle_chat" and cand.get("base_path") == "/v1" and not (out["tests"].get("text") or {}).get("ok"):
        alt = {**cand, "api": "mantle_responses", "base_path": "/openai/v1"}
        out2 = _probe_one(alt, assets)
        if (out2["tests"].get("text") or {}).get("ok"):
            out2["tests"]["v1_chat_error"] = (out["tests"].get("text") or {}).get("error")
            return out2
    return out


def _probe_one(cand: dict, assets: dict[str, Path]) -> dict:
    cfg = dict(cand)
    tests: dict[str, Any] = {}
    out = {**cand, "tests": tests, "probed_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")}
    if cand["api"] == "pegasus_invoke":
        v = _try(cfg, None, [Part.t("What word and number are written in this video? Answer briefly."),
                             Part("video", data=assets["video"].read_bytes(), fmt="mp4")], max_output_tokens=2000)
        v["verified"] = v["ok"] and _seen(v.get("text", ""), "MANGO")
        tests["video"] = v
        tests["text"] = {"ok": v["ok"], "note": "video-only model"}
        if v["verified"]:
            va = _try(cfg, None, [Part.t("Listen to the audio track of this video. What number of apples does the speaker say? "
                                         "Reply with the digits."), Part("video", data=assets["video"].read_bytes(), fmt="mp4")],
                      max_output_tokens=2000)
            va["verified"] = va["ok"] and _heard(va.get("text", ""))
            tests["video_audio_track"] = va
        return out
    # --- text + max output tokens
    for mt in MAX_TOKEN_LADDER:
        t = _try(cfg, None, [Part.t("What is 17*3? Reply with just the number.")], max_output_tokens=mt)
        t["max_tokens_tried"] = mt
        tests.setdefault("text_attempts", []).append({k: t.get(k) for k in ("ok", "error", "max_tokens_tried")})
        if t["ok"]:
            t["verified"] = "51" in t.get("text", "")
            tests["text"] = t
            tests["max_output_tokens"] = mt
            cfg["_max_ok"] = mt
            break
        low = t.get("error", "").lower()
        # only walk down the ladder when the request was REJECTED for its size; throttling / timeouts are not that
        if t.get("error", "").startswith(("CallTimeout", "ThrottledError")) or not any(
                w in low for w in ("max", "token", "length", "exceed")):
            tests["text"] = t
            break
    else:
        tests["text"] = t
    if not tests["text"]["ok"]:
        return out
    # --- system prompt
    s = _try(cfg, "You must end every reply with the exact word PINEAPPLE.", [Part.t("What is 2+2?")])
    s["verified"] = s["ok"] and "PINEAPPLE" in s.get("text", "").upper()
    tests["system"] = s
    if not s["ok"]:
        cfg["system_prompt"] = False
    # --- reasoning
    q = "How many prime numbers are there between 100 and 200? Think carefully, then reply with the number."
    base = _try(cfg, None, [Part.t(q)])
    tests["reasoning_default"] = {**base, "verified": "21" in base.get("text", "")}
    for rc in reasoning_candidates(cand):
        over = {"reasoning": {k: v for k, v in rc.items() if k != "omit_max_tokens"}}
        if rc.get("omit_max_tokens"):
            over["omit_max_tokens"] = True
        if "budget_tokens" in json.dumps(rc):
            over["max_output_tokens"] = max(32000, PROBE_TOKENS) if tests.get("max_output_tokens", 0) >= 32000 else tests.get("max_output_tokens", 16000)
            if over["max_output_tokens"] <= 16000:
                over["reasoning"] = {"additional_model_request_fields": {"thinking": {"type": "enabled", "budget_tokens": over["max_output_tokens"] // 2}}}
        r = _try(cfg, None, [Part.t(q)], **over)
        r["config"] = over
        r["verified"] = r["ok"] and "21" in r.get("text", "")
        tests.setdefault("reasoning_attempts", []).append(r)
        # Claude adaptive thinking may legitimately emit no visible thinking on an easy question
        if r["ok"] and (r["has_reasoning"] or cand["family"] == "claude"):
            tests["reasoning"] = r
            break
    # --- image
    img = assets["image"].read_bytes()
    i = _retry_check(lambda: _try(cfg, None, [Part("image", data=img, fmt="png"),
                                              Part.t("What text is written in the image? Answer briefly.")]),
                     lambda r: _seen(r.get("text", ""), "ZEBRA"), tries=2)
    if i["ok"] and not i["verified"]:
        # second, non-OCR check: some VLMs misread particular rendered fonts although they clearly see the image
        j = _try(cfg, None, [Part("image", data=assets["shape"].read_bytes(), fmt="png"),
                             Part.t("What shape is shown in the image and what colour is it? Answer briefly.")])
        i["second_check"] = {k: j.get(k) for k in ("ok", "text", "error")}
        low = (j.get("text") or "").lower()
        i["verified"] = j["ok"] and "green" in low and ("circle" in low or "disc" in low or "disk" in low or "dot" in low)
        i["ocr_check_failed"] = True
    tests["image"] = i
    if i["verified"] and (tests.get("system") or {}).get("ok"):
        # the harness always sends a system prompt together with media: make sure that combination is accepted
        si = _try(cfg, "You are a careful assistant.", [Part("image", data=assets["shape"].read_bytes(), fmt="png"),
                                                        Part.t("What colour is the circle? Answer briefly.")])
        si["verified"] = si["ok"] and "green" in (si.get("text") or "").lower()
        tests["image_with_system"] = si
    if i["verified"]:
        best = 1
        for n in IMAGE_COUNTS:
            nums = [100 + (37 * k + 11) % 900 for k in range(n)]
            parts: list[Part] = []
            for k, v in enumerate(nums):
                parts += [Part.t(f"Image {k + 1}:"), Part("image", data=number_image(v), fmt="png")]
            parts.append(Part.t(f"There are {n} images, each showing one number. Reply with the number shown in image 2 "
                                f"and the number shown in image {n}, separated by a comma."))
            m = _try(cfg, None, parts)
            m["n"] = n
            m["verified"] = m["ok"] and str(nums[1]) in m.get("text", "") and str(nums[-1]) in m.get("text", "")
            tests.setdefault("multi_image", []).append(m)
            if not m["ok"]:
                break
            if m["verified"]:
                best = n
        tests["max_images_verified"] = best
        tests["max_images_accepted"] = max([m["n"] for m in tests["multi_image"] if m["ok"]] or [1])
    # --- video (Converse only: Mantle chat has no video part)
    if cand["api"] == "converse":
        v = _retry_check(lambda: _try(cfg, None, [Part("video", data=assets["video"].read_bytes(), fmt="mp4"),
                                                  Part.t("What word and number are written in this video? Answer briefly.")]),
                         lambda r: _seen(r.get("text", ""), "MANGO"))
        tests["video"] = v
    # --- audio
    if cand["api"] in ("converse", "mantle_chat"):
        a = _retry_check(lambda: _try(cfg, None, [
            Part("audio", data=assets["speech"].read_bytes(), fmt="wav"),
            Part.t("Listen to the audio. What number of apples does the speaker say? Reply with the digits.")]),
            lambda r: _heard(r.get("text", "")))
        tests["audio"] = a
        if a["verified"] and (tests.get("system") or {}).get("ok"):
            sa = _try(cfg, "You are a careful assistant.", [Part("audio", data=assets["speech"].read_bytes(), fmt="wav"),
                                                            Part.t("What number of apples does the speaker say? Reply with the digits.")])
            sa["verified"] = sa["ok"] and _heard(sa.get("text", ""))
            tests["audio_with_system"] = sa
        if a["verified"]:
            b = _try(cfg, None, [Part("audio", data=assets["beeps"].read_bytes(), fmt="wav"),
                                 Part.t("How many separate beeps are in this audio? Reply with the number.")])
            b["verified"] = b["ok"] and bool(re.search(r"\b3\b|three", b.get("text", "").lower()))
            tests["audio_nonspeech"] = b
            if "video" in tests and tests["video"].get("verified"):
                va = _try(cfg, None, [Part("video", data=assets["video"].read_bytes(), fmt="mp4"),
                                      Part.t("Listen to the audio track of this video. What number of apples does the speaker say? Reply with the digits.")])
                va["verified"] = va["ok"] and _heard(va.get("text", ""))
                tests["video_audio_track"] = va
    # --- tool use
    tool = [{"name": "get_weather", "description": "Get the current weather for a city.",
             "parameters": {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]}}]
    tu = _try(cfg, None, [Part.t("What is the weather in Paris right now? Use the get_weather tool.")], tools=tool)
    tu["verified"] = tu["ok"] and any(tc.get("name") == "get_weather" for tc in tu.get("tool_calls", []))
    tests["tool_use"] = tu
    return out


def run_probe(only: Optional[list[str]] = None, workers: int = 12, merge: bool = True,
              skip: Optional[list[str]] = None) -> dict:
    assets = ensure_assets()
    cands = discover()
    if only:
        pats = [re.compile(p) for p in only]
        cands = [c for c in cands if any(p.search(c["model_key"]) or p.search(c["model_id"]) for p in pats)]
    if skip:
        spats = [re.compile(p) for p in skip]
        cands = [c for c in cands if not any(p.search(c["model_key"]) for p in spats)]
    print(f"[probe] {len(cands)} candidates")
    if not merge and RESULTS_PATH.exists():
        RESULTS_PATH.unlink()
    own: dict[str, Any] = {}
    with cf.ThreadPoolExecutor(workers) as ex:
        futs = {ex.submit(probe_one, c, assets): c for c in cands}
        for f in cf.as_completed(futs):
            c = futs[f]
            try:
                res = f.result()
            except Exception as e:  # noqa: BLE001
                res = {**c, "tests": {"text": {"ok": False, "error": f"probe crashed: {e}"}}}
            own[c["model_key"]] = res
            t = res["tests"]
            flags = " ".join(f"{k}={'Y' if isinstance(t.get(k), dict) and t[k].get('verified') else '-'}"
                             for k in ("text", "system", "image", "video", "audio", "tool_use"))
            print(f"[probe] {c['model_key']:<40} {c['api']:<17} {flags} reasoning={'Y' if 'reasoning' in t else '-'} "
                  f"imgs={t.get('max_images_verified', '-')} err={(t.get('text') or {}).get('error', '')[:90]}", flush=True)
            _save({c["model_key"]: res})     # incremental: a slow / throttled model never blocks the others' results
    return _save({})


def _save(new: dict) -> dict:
    """Merge `new` results into the results file under a lock (safe with concurrent probe runs)."""
    import fcntl
    RESULTS_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(RESULTS_PATH.with_suffix(".lock"), "w") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        models = json.loads(RESULTS_PATH.read_text()).get("models", {}) if RESULTS_PATH.exists() else {}
        models.update(new)
        doc = {"probed_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), "region": REGION,
               "models": dict(sorted(models.items()))}
        tmp = RESULTS_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(doc, indent=1, default=str))
        tmp.replace(RESULTS_PATH)
    return doc


# ------------------------------------------------------------------ catalog
def catalog_entry(res: dict) -> Optional[dict]:
    t = res["tests"]
    ok = lambda k: isinstance(t.get(k), dict) and bool(t[k].get("verified"))  # noqa: E731
    if res["api"] == "pegasus_invoke":
        if not ok("video"):
            return None
        hears = ok("video_audio_track")
        return {"family": res["family"], "api": res["api"], "model_id": res["model_id"], "region": res["region"],
                "modalities": ["video"], "tool_use": False, "max_output_tokens": 4096, "system_prompt": False,
                "video_audio_track": hears, "min_video_side": 360, "verified_at": res.get("probed_at", "")[:10],
                "notes": "TwelveLabs Pegasus via InvokeModel; exactly one video + text prompt; native pathway only; "
                         "videos below 360 px are upscaled (API minimum); "
                         + ("hears the video's audio track" if hears else "did NOT report the spoken audio track in the probe "
                            "-> instances that need audio are unsupported")}
    if not (t.get("text") or {}).get("ok"):
        return None
    notes = []
    mods = [m for m in ("image", "video", "audio") if ok(m)]
    e: dict[str, Any] = {"family": res["family"], "api": res["api"], "model_id": res["model_id"], "region": res["region"],
                         "modalities": mods, "tool_use": ok("tool_use"),
                         "max_output_tokens": int(t.get("max_output_tokens", 16000))}
    if res["family"] not in ("claude", "gpt"):
        # smaller-context models accept a huge maxTokens on a tiny prompt but can then fail on image-heavy prompts
        e["max_output_tokens"] = min(e["max_output_tokens"], 32000)
    for k in ("base_path", "max_tokens_param"):
        if res.get(k):
            e[k] = res[k]
    if not (t.get("system") or {}).get("ok"):
        e["system_prompt"] = False
        notes.append("no system role: system prompt is prepended to the user turn")
    elif not ok("system"):
        notes.append("system prompt accepted; the probe's system instruction was not followed")
    for mm in ("image", "audio"):
        ws = t.get(f"{mm}_with_system")
        if ws and not ws.get("ok"):
            e["system_prompt"] = False
            notes.append(f"rejects a system message together with {mm} input: system prompt is prepended to the user turn")
    if "reasoning" in t:
        conf = t["reasoning"]["config"]
        e["reasoning"] = conf["reasoning"]
        if conf.get("omit_max_tokens"):
            e["omit_max_tokens"] = True
        if conf.get("max_output_tokens"):
            e["max_output_tokens"] = max(e["max_output_tokens"], conf["max_output_tokens"]) if "budget_tokens" not in json.dumps(conf) else conf["max_output_tokens"]
    elif (t.get("reasoning_default") or {}).get("has_reasoning"):
        notes.append("reasons by default (reasoning content returned without configuration)")
    if "image" in mods:
        e["max_images"] = int(t.get("max_images_verified", 1))
        if t.get("max_images_accepted", 0) > e["max_images"]:
            notes.append(f"API accepted {t['max_images_accepted']} images but the read-back check passed only up to {e['max_images']}")
    if (t.get("image") or {}).get("ocr_check_failed") and "image" in mods:
        notes.append("image verified by a shape/colour check; the probe's rendered-text (OCR) check was answered wrongly")
    for m in ("image", "video", "audio"):
        tm = t.get(m) or {}
        if tm.get("ok") and not tm.get("verified"):
            notes.append(f"{m} block accepted but content check failed -> not listed as supported")
    if "audio" in mods:
        if ok("audio_nonspeech"):
            notes.append("audio: speech and non-speech (beep count) checks passed")
        else:
            notes.append("audio: speech check passed; non-speech beep-count check failed")
        if "video_audio_track" in t:
            e["video_audio_track"] = ok("video_audio_track")
            notes.append("hears the audio track inside a video block" if ok("video_audio_track")
                         else "does NOT hear the audio track inside a video block (audio is sent as a separate block)")
    if not ok("text"):
        notes.append("text sanity answer was wrong/empty in probe")
    tu = t.get("tool_use") or {}
    if not tu.get("ok") and tu.get("error"):
        m = re.search(r'message\\?":\s*\\?"([^"\\]{10,200})', tu["error"])
        notes.append("tool-use probe rejected" + (f": {m.group(1)}" if m else ""))
    if res.get("lifecycle") not in (None, "ACTIVE", "available", "PROFILE_ONLY"):
        notes.append(f"lifecycle: {res['lifecycle']}")
    e["verified_at"] = res.get("probed_at", "")[:10]
    e["notes"] = "; ".join(notes)
    return e


def write_models_yaml(doc: Optional[dict] = None) -> dict:
    import yaml
    doc = doc or json.loads(RESULTS_PATH.read_text())
    dates = fetch_release_dates()
    models = {}
    for key, res in doc["models"].items():
        e = catalog_entry(res)
        if e:
            rd = dates.get(_base_id(e["model_id"]))
            e = {**{k: v for k, v in e.items() if k not in ("verified_at", "notes")},
                 "release_date": rd["date"] if rd else None, "release_date_source": rd["source"] if rd else "unresolved",
                 "verified_at": e["verified_at"], "notes": e["notes"]}
            if res["tests"].get("v1_chat_error"):
                e["notes"] = "; ".join(x for x in (e["notes"], "Mantle /v1 chat completions does not serve this model; "
                                                   "uses the Responses API under /openai/v1") if x)
            models[key] = e
    order = {"claude": 0, "gpt": 1, "open": 2, "amazon": 3, "other": 4}
    models = dict(sorted(models.items(), key=lambda kv: (order.get(kv[1]["family"], 9), kv[0])))
    header = (f"# GENERATED by `wowbench probe-models` from configs/model_probe_results.json ({doc['probed_at']}).\n"
              "# Every modality / tool_use / reasoning / max_images value was verified by a real call in "
              f"{doc['region']}.\n# Re-run `wowbench probe-models` to refresh; hand edits are overwritten.\n")
    MODELS_YAML.write_text(header + yaml.safe_dump({"models": models}, sort_keys=False, width=160, allow_unicode=True))
    return models


def main(argv: Optional[list[str]] = None) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="wowbench probe-models")
    ap.add_argument("--only", nargs="*", help="regexes on model key / id; probe only these (results are merged)")
    ap.add_argument("--skip", nargs="*", help="regexes on model key; do not probe these (their saved results are kept)")
    ap.add_argument("--workers", type=int, default=12)
    ap.add_argument("--fresh", action="store_true", help="discard previous probe results instead of merging")
    ap.add_argument("--yaml-only", action="store_true", help="regenerate models.yaml from saved results")
    ap.add_argument("--retry-cap", type=int, default=None, help="seconds to keep retrying a throttled call (default 420)")
    a = ap.parse_args(argv)
    if a.retry_cap:
        global RETRY_CAP_S
        RETRY_CAP_S = a.retry_cap
    doc = None if a.yaml_only else run_probe(a.only, a.workers, merge=not a.fresh, skip=a.skip)
    models = write_models_yaml(doc)
    print(f"[probe] wrote {MODELS_YAML} with {len(models)} verified models")
    return 0
