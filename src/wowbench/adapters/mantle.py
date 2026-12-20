"""Bedrock Mantle (OpenAI-compatible) adapter: chat.completions and Responses API.

Routes verified 2026-12-19:
  https://bedrock-mantle.<region>.api.aws/v1          open-weight models (chat/completions, responses)
  https://bedrock-mantle.<region>.api.aws/openai/v1   OpenAI GPT frontier models (chat/completions, responses)
Auth is a short-lived bearer token from aws_bedrock_token_generator (regenerated periodically and on 401/403).
"""
from __future__ import annotations

import base64
import threading
import time
from typing import Any, Optional

from .base import (Adapter, CallTimeout, DEFAULT_MAX_OUTPUT_TOKENS, DEFAULT_TIMEOUT_S, FatalModelError, GenResult,
                   Part, ThrottledError, TransientError, UnsupportedInputError, merge_system)

TOKEN_TTL_S = 20 * 60
_tok_lock = threading.Lock()
_tokens: dict[str, tuple[str, float]] = {}
_http_lock = threading.Lock()
_http: dict[int, Any] = {}

_MIME = {"png": "image/png", "jpeg": "image/jpeg", "jpg": "image/jpeg", "gif": "image/gif", "webp": "image/webp"}


def get_token(region: str, force: bool = False) -> str:
    with _tok_lock:
        tok = _tokens.get(region)
        if force or tok is None or time.time() - tok[1] > TOKEN_TTL_S:
            from aws_bedrock_token_generator import provide_token
            _tokens[region] = (provide_token(region=region), time.time())
        return _tokens[region][0]


def _client(timeout_s: float):
    import httpx
    with _http_lock:
        k = int(timeout_s)
        if k not in _http:
            _http[k] = httpx.Client(timeout=httpx.Timeout(timeout_s, connect=30),
                                    limits=httpx.Limits(max_connections=64, max_keepalive_connections=16))
        return _http[k]


def base_url(cfg: dict) -> str:
    region = cfg.get("region", "us-west-2")
    return cfg.get("base_url") or f"https://bedrock-mantle.{region}.api.aws{cfg.get('base_path', '/v1')}"


def _data_url(p: Part) -> str:
    return f"data:{_MIME.get(p.fmt, 'image/' + str(p.fmt))};base64,{base64.b64encode(p.data).decode()}"


def _trim(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {k: ("<trimmed>" if k in ("encrypted_content",) else _trim(v)) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_trim(v) for v in obj]
    if isinstance(obj, str) and len(obj) > 20000:
        return obj[:20000] + f"...<{len(obj)} chars>"
    return obj


def post(cfg: dict, route: str, body: dict) -> dict:
    """One POST with error classification. Refreshes the token once on 401/403."""
    import httpx
    region = cfg.get("region", "us-west-2")
    url = base_url(cfg) + route
    for attempt in (0, 1):
        tok = get_token(region, force=attempt == 1)
        try:
            r = _client(cfg.get("timeout_s", DEFAULT_TIMEOUT_S)).post(
                url, json=body, headers={"Authorization": f"Bearer {tok}", "content-type": "application/json"})
        except httpx.TimeoutException as e:
            raise CallTimeout(f"{type(e).__name__}: {e}") from e
        except httpx.HTTPError as e:
            raise TransientError(f"{type(e).__name__}: {e}") from e
        if r.status_code in (401, 403) and attempt == 0:
            continue
        break
    if r.status_code == 200:
        try:
            return r.json()
        except Exception as e:  # noqa: BLE001
            raise TransientError(f"non-JSON 200 response: {r.text[:200]}") from e
    txt = r.text[:600]
    low = txt.lower()
    if r.status_code == 429 or r.status_code == 503 or "throttl" in low or "too many" in low or "rate limit" in low:
        raise ThrottledError(f"HTTP {r.status_code}: {txt}")
    if r.status_code in (408, 504):
        raise CallTimeout(f"HTTP {r.status_code}: {txt}")
    if r.status_code >= 500 or r.status_code in (401, 403):
        raise TransientError(f"HTTP {r.status_code}: {txt}")
    if "does not support" in low and "modality" in low or "does not support image" in low or "does not support audio" in low:
        raise UnsupportedInputError(f"HTTP {r.status_code}: {txt}")
    raise FatalModelError(f"HTTP {r.status_code}: {txt}")


class MantleChatAdapter(Adapter):
    api = "mantle_chat"

    def build_request(self, system, parts, cfg, tools) -> dict:
        system, parts = merge_system(system, parts, cfg)
        content: list[dict] = []
        for p in parts:
            if p.kind == "text":
                content.append({"type": "text", "text": p.text or ""})
            elif p.kind == "image":
                content.append({"type": "image_url", "image_url": {"url": _data_url(p)}})
            elif p.kind == "audio":
                content.append({"type": "input_audio",
                                "input_audio": {"data": base64.b64encode(p.data).decode(), "format": p.fmt}})
            else:
                raise UnsupportedInputError(f"mantle_chat cannot send {p.kind}")
        if all(c["type"] == "text" for c in content):
            user_content: Any = "\n\n".join(c["text"] for c in content)
        else:
            user_content = content
        msgs = ([{"role": "system", "content": system}] if system else []) + [{"role": "user", "content": user_content}]
        body: dict[str, Any] = {"model": cfg["model_id"], "messages": msgs}
        body[cfg.get("max_tokens_param", "max_tokens")] = int(cfg.get("max_output_tokens", DEFAULT_MAX_OUTPUT_TOKENS))
        if cfg.get("temperature") is not None:
            body["temperature"] = cfg["temperature"]
        effort = (cfg.get("reasoning") or {}).get("effort")
        if effort:
            body["reasoning_effort"] = effort
        body.update((cfg.get("reasoning") or {}).get("extra_body") or {})
        if tools:
            body["tools"] = [{"type": "function", "function": {"name": t["name"], "description": t.get("description", ""),
                                                               "parameters": t["parameters"]}} for t in tools]
        return body

    def _call(self, system, parts, cfg, tools) -> GenResult:
        data = post(cfg, "/chat/completions", self.build_request(system, parts, cfg, tools))
        ch = (data.get("choices") or [{}])[0]
        msg = ch.get("message") or {}
        text = msg.get("content") or ""
        if isinstance(text, list):
            text = "\n".join(x.get("text", "") for x in text if isinstance(x, dict))
        reasoning = msg.get("reasoning") or msg.get("reasoning_content") or ""
        tool_calls = [{"name": tc.get("function", {}).get("name"), "input": tc.get("function", {}).get("arguments")}
                      for tc in (msg.get("tool_calls") or [])]
        stop = ch.get("finish_reason")
        refusal = bool(msg.get("refusal")) or stop == "content_filter"
        if msg.get("refusal") and not text:
            text = msg["refusal"]
        return GenResult(text=text, reasoning=reasoning if isinstance(reasoning, str) else str(reasoning),
                         usage=dict(data.get("usage") or {}), raw=_trim(data),
                         stop_reason="max_tokens" if stop == "length" else stop, refusal=refusal, tool_calls=tool_calls)


class MantleResponsesAdapter(Adapter):
    api = "mantle_responses"

    def build_request(self, system, parts, cfg, tools) -> dict:
        system, parts = merge_system(system, parts, cfg)
        content: list[dict] = []
        for p in parts:
            if p.kind == "text":
                content.append({"type": "input_text", "text": p.text or ""})
            elif p.kind == "image":
                content.append({"type": "input_image", "image_url": _data_url(p), "detail": cfg.get("image_detail", "high")})
            else:
                raise UnsupportedInputError(f"mantle_responses cannot send {p.kind}")
        body: dict[str, Any] = {"model": cfg["model_id"], "input": [{"role": "user", "content": content}],
                                "max_output_tokens": int(cfg.get("max_output_tokens", DEFAULT_MAX_OUTPUT_TOKENS)),
                                "store": False}
        if system:
            body["instructions"] = system
        if cfg.get("temperature") is not None:
            body["temperature"] = cfg["temperature"]
        r = cfg.get("reasoning") or {}
        if r.get("effort"):
            body["reasoning"] = {"effort": r["effort"], **({"summary": r["summary"]} if r.get("summary") else {})}
        if tools:
            body["tools"] = [{"type": "function", "name": t["name"], "description": t.get("description", ""),
                              "parameters": t["parameters"]} for t in tools]
        return body

    def _call(self, system, parts, cfg, tools) -> GenResult:
        data = post(cfg, "/responses", self.build_request(system, parts, cfg, tools))
        if data.get("error"):
            raise FatalModelError(f"responses error: {data['error']}")
        texts, reasoning, tool_calls, refusal = [], [], [], False
        for item in data.get("output") or []:
            typ = item.get("type")
            if typ == "message":
                for c in item.get("content") or []:
                    if c.get("type") == "output_text":
                        texts.append(c.get("text", ""))
                    elif c.get("type") == "refusal":
                        refusal = True
                        texts.append(c.get("refusal", ""))
            elif typ == "reasoning":
                for s in (item.get("summary") or []) + (item.get("content") or []):
                    if isinstance(s, dict) and s.get("text"):
                        reasoning.append(s["text"])
            elif typ == "function_call":
                tool_calls.append({"name": item.get("name"), "input": item.get("arguments")})
        stop = data.get("status")
        if stop == "incomplete":
            reason = (data.get("incomplete_details") or {}).get("reason")
            stop = "max_tokens" if reason == "max_output_tokens" else f"incomplete:{reason}"
            refusal = refusal or reason == "content_filter"
        return GenResult(text="\n".join(t for t in texts if t), reasoning="\n".join(reasoning),
                         usage=dict(data.get("usage") or {}), raw=_trim(data), stop_reason=stop, refusal=refusal,
                         tool_calls=tool_calls)
