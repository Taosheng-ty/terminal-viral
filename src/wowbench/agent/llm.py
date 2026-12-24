"""Thin LLM clients for the agentic pathway (kept separate from wowbench.adapters on purpose).

A neutral conversation history is rendered into each API's wire format on every call:

    {"role": "user", "text": str, "images": [Img]}
    {"role": "assistant", "text": str, "tool_calls": [{"id", "name", "args"}], "raw": {api: payload}}
    {"role": "tool", "results": [{"id", "name", "text", "images": [Img], "is_error": bool}], "extra_text": str}

`raw` keeps the provider's own assistant payload (reasoning blocks, encrypted reasoning items) so it can
be replayed unchanged; when it is absent the turn is rebuilt from text + tool_calls.
"""
from __future__ import annotations

import base64
import json
import random
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

MANTLE_BASE_URLS = ("https://bedrock-mantle.{region}.api.aws/v1", "https://bedrock-mantle.{region}.api.aws/openai/v1")
THROTTLE_BUDGET_S = 30 * 60        # cumulative backoff allowed per call before giving up
TRANSIENT_MAX_ATTEMPTS = 6


@dataclass
class Img:
    data: Optional[bytes]           # None once dropped from context
    fmt: str                        # "png" | "jpeg"
    path: str = ""                  # path inside the sandbox (for notes)
    saved_as: str = ""              # file name in the trajectory image dir
    width: int = 0                  # pixel size as sent (0 = unknown); used for token estimates
    height: int = 0

    @property
    def live(self) -> bool:
        return self.data is not None


@dataclass
class LLMResponse:
    text: str = ""
    tool_calls: list[dict] = field(default_factory=list)   # {"id", "name", "args": dict | None, "raw_args": str}
    reasoning: str = ""
    stop_reason: str = ""
    usage: dict = field(default_factory=dict)
    raw: Any = None                 # provider payload to replay
    latency_s: float = 0.0


class LLMError(Exception):
    """kind: fatal | invalid_request | context | size | image | throttle_exhausted | transient_exhausted"""

    def __init__(self, kind: str, message: str):
        super().__init__(message)
        self.kind = kind


_CONTEXT_PAT = re.compile(
    r"too long|context (length|window|limit)|maximum context|max(imum)? (input )?tokens|token limit|too many (input )?tokens(?!, please wait)"
    r"|exceeds? the (model'?s? )?(maximum|max|limit)|input is too large|prompt is too long|reduce the length"
    r"|too large for model", re.I)
# The request body (in practice: the image bytes) is too big. Unlike a context-length error this says nothing about
# tokens, so clipping text does not help; the episode reacts by lowering its image byte budget.
#   kimi-k2.5 on Converse: "Request exceeds the maximum allowed size" (about 2.5 MB of images)
#   grok-4.7 on Converse:  "media inputs exceed the remaining encoded media budget after processing" (about 19 MB)
_SIZE_PAT = re.compile(
    r"exceeds the maximum allowed size|encoded media budget|request too large|request entity too large|payload size"
    r"|payload too large|content length exceeds|body is too large|request size", re.I)
# Opaque rejection without a cause. Seen from GPT models on Converse for (a) too many image bytes (about 18 MB of
# noise JPEG, about 10 MB of large real photos) and (b) sporadically for small requests that pass when repeated.
_INVALID_PAT = re.compile(r"the provided request is not valid", re.I)
_IMAGE_PAT = re.compile(r"image|vision|modalit|multimodal|media", re.I)
# server-side rejection of a specific image that comes back as a 5xx (vLLM: "GLM aspect ratio must be below 200:1, got
# 1x1200"); retrying is pointless, the episode has to drop or resize the image instead
# provider-side output block (Bedrock: ValidationException "Output blocked by content filtering policy"); the model
# did answer, the provider withheld it -> status "refusal", never a retry and never a harness error
_PROVIDER_BLOCK_PAT = re.compile(r"content filter|blocked by content|output blocked|guardrail|content_filter|content management policy", re.I)
_IMAGE_REJECT_PAT = re.compile(r"aspect ratio|image (?:size|dimensions?|resolution)[^.]*(?:must|below|above|exceed|at least|at most)"
                               r"|(?:too small|too large) (?:an )?image|image[^.]*too (?:small|large)|(?:min|max)imum image", re.I)


def classify_error(exc: Exception) -> tuple[str, str]:
    """-> (kind, message); kind in throttle | transient | auth | size | context | invalid_request | image | refusal | fatal."""
    msg = f"{type(exc).__name__}: {exc}"
    code, status = None, None
    resp = getattr(exc, "response", None)
    if isinstance(resp, dict):                                   # botocore ClientError
        code = (resp.get("Error") or {}).get("Code")
        status = (resp.get("ResponseMetadata") or {}).get("HTTPStatusCode")
    else:
        status = getattr(exc, "status_code", None)
    name = type(exc).__name__
    low = str(exc).lower()
    if code in ("ThrottlingException", "TooManyRequestsException", "ServiceUnavailableException",
                "ModelNotReadyException", "ServiceQuotaExceededException") or status == 429:
        return "throttle", msg
    if status == 503 or "too many requests" in low or "rate limit" in low or "throttl" in low or "overloaded" in low:
        return "throttle", msg
    if code in ("ExpiredTokenException", "UnrecognizedClientException", "ExpiredToken") or status in (401, 403) and code != "AccessDeniedException":
        return "auth", msg
    if _PROVIDER_BLOCK_PAT.search(low):
        return "refusal", msg
    if _IMAGE_REJECT_PAT.search(low):
        return "image", msg
    if code in ("InternalServerException", "ModelTimeoutException", "ModelErrorException", "ModelStreamErrorException") \
            or (isinstance(status, int) and status >= 500) or status in (408, 409):
        return "transient", msg
    if name in ("ReadTimeoutError", "ConnectTimeoutError", "EndpointConnectionError", "ConnectionClosedError",
                "ConnectionError", "APIConnectionError", "APITimeoutError", "ProtocolError", "ResponseStreamingError",
                "TimeoutError", "ConnectionResetError", "RemoteProtocolError", "ReadTimeout", "ConnectTimeout"):
        return "transient", msg
    if status == 413 or _SIZE_PAT.search(low):
        return "size", msg
    if _CONTEXT_PAT.search(low):
        return "context", msg
    if _INVALID_PAT.search(low):
        return "invalid_request", msg
    if _IMAGE_PAT.search(low):
        return "image", msg
    return "fatal", msg


_ARG_KEYS = ("command", "path", "answer", "timeout", "max_side")


def parse_tool_args(raw: Any) -> Optional[dict]:
    """Parse tool-call arguments. Besides strict JSON, tolerates the common ways models break it (trailing junk
    after a complete string value, double-encoded JSON) so that a slip in JSON syntax does not cost a turn."""
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str):
        return None
    if not raw.strip():
        return {}
    try:
        v = json.loads(raw)
        if isinstance(v, str):                       # double-encoded
            v = json.loads(v)
        return v if isinstance(v, dict) else None
    except Exception:
        pass
    out: dict = {}
    dec = json.JSONDecoder()
    for key in _ARG_KEYS:
        m = re.search(r'"%s"\s*:\s*' % key, raw)
        if not m:
            continue
        try:
            val, _ = dec.raw_decode(raw, m.end())
        except Exception:
            continue
        if isinstance(val, (str, int, float)):
            out[key] = val
    return out or None


def _args_json(tc: dict) -> str:
    """Arguments of a past tool call as VALID JSON. Arguments the model produced as broken JSON are wrapped, because
    providers reject a history that replays unparseable arguments (seen on Mantle: 400 "Unterminated string")."""
    if isinstance(tc.get("args"), dict):
        return json.dumps(tc["args"], ensure_ascii=False)
    return json.dumps({"unparseable_arguments": str(tc.get("raw_args") or "")[:4000]}, ensure_ascii=False)


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _data_url(img: Img) -> str:
    return f"data:image/{img.fmt};base64,{_b64(img.data)}"


def _add_usage(total: dict, u: dict) -> None:
    for k, v in u.items():
        if isinstance(v, (int, float)):
            total[k] = total.get(k, 0) + v


# ----------------------------------------------------------------------------
# base client
# ----------------------------------------------------------------------------
class BaseClient:
    api = "base"
    native_tools = True

    def __init__(self, model_cfg: dict):
        self.cfg = model_cfg
        self.model_id = model_cfg["model_id"]
        self.region = model_cfg.get("region") or "us-west-2"
        self.max_tokens = int(model_cfg.get("max_output_tokens") or 16000)
        self.reasoning = model_cfg.get("reasoning") or None
        self.family = model_cfg.get("family") or "other"
        self.images_in_tool_result = False
        self.timeout_s = float(model_cfg.get("request_timeout_s") or 900)

    def complete(self, system: str, history: list[dict], tools: Optional[list[dict]]) -> LLMResponse:
        raise NotImplementedError

    def refresh_auth(self) -> None:
        pass

    def on_fatal(self, message: str) -> bool:
        """Chance to adapt (e.g. switch endpoint) after a non-retryable error. True = retry the call."""
        return False


# ----------------------------------------------------------------------------
# Bedrock Converse
# ----------------------------------------------------------------------------
class ConverseClient(BaseClient):
    api = "converse"

    def __init__(self, model_cfg: dict):
        super().__init__(model_cfg)
        self.images_in_tool_result = bool(model_cfg.get("images_in_tool_result", self.family == "claude"))
        self._client = None

    def _c(self):
        if self._client is None:
            import boto3
            from botocore.config import Config
            self._client = boto3.client("bedrock-runtime", region_name=self.region,
                                        config=Config(read_timeout=self.timeout_s, connect_timeout=30,
                                                      retries={"max_attempts": 1, "mode": "standard"}))
        return self._client

    def refresh_auth(self) -> None:
        self._client = None

    # -- rendering ---------------------------------------------------------
    @staticmethod
    def _img_block(img: Img) -> dict:
        return {"image": {"format": img.fmt, "source": {"bytes": img.data}}}

    def render(self, history: list[dict]) -> list[dict]:
        out: list[dict] = []

        def push(role: str, content: list[dict]):
            if out and out[-1]["role"] == role:
                out[-1]["content"].extend(content)
            else:
                out.append({"role": role, "content": content})

        for m in history:
            if m["role"] == "user":
                content = [{"text": m.get("text") or "(empty)"}]
                content += [self._img_block(i) for i in m.get("images", []) if i.live]
                push("user", content)
            elif m["role"] == "assistant":
                raw = (m.get("raw") or {}).get("converse")
                if raw:
                    content = [b for b in raw if not ("text" in b and not str(b["text"]).strip())]
                else:
                    content = []
                    if (m.get("text") or "").strip():
                        content.append({"text": m["text"]})
                    for tc in m.get("tool_calls", []):
                        content.append({"toolUse": {"toolUseId": tc["id"], "name": tc["name"],
                                                    "input": json.loads(_args_json(tc))}})
                if not content:
                    content = [{"text": "(no output)"}]
                push("assistant", content)
            else:  # tool
                results, siblings = [], []
                for r in m["results"]:
                    rc = [{"text": r.get("text") or "(no output)"}]
                    live = [i for i in r.get("images", []) if i.live]
                    if live and self.images_in_tool_result:
                        rc += [self._img_block(i) for i in live]
                    elif live:
                        for i in live:
                            siblings.append({"text": f"[image returned by view_image: {i.path}]"})
                            siblings.append(self._img_block(i))
                    results.append({"toolResult": {"toolUseId": r["id"], "content": rc,
                                                   "status": "error" if r.get("is_error") else "success"}})
                content = results + siblings
                if m.get("extra_text"):
                    content.append({"text": m["extra_text"]})
                push("user", content)
        return out

    def complete(self, system, history, tools):
        kwargs: dict[str, Any] = {
            "modelId": self.model_id,
            "messages": self.render(history),
        }
        inf: dict[str, Any] = {}
        if not self.cfg.get("omit_max_tokens"):
            inf["maxTokens"] = self.max_tokens
        if self.cfg.get("temperature") is not None:
            inf["temperature"] = self.cfg["temperature"]
        if inf:
            kwargs["inferenceConfig"] = inf
        if system:
            kwargs["system"] = [{"text": system}]
        if tools:
            kwargs["toolConfig"] = {"tools": [{"toolSpec": {"name": t["name"], "description": t["description"],
                                                            "inputSchema": {"json": t["parameters"]}}} for t in tools]}
        extra = _converse_reasoning_fields(self.reasoning)
        if extra:
            kwargs["additionalModelRequestFields"] = extra
        t0 = time.time()
        r = self._c().converse(**kwargs)
        msg = (r.get("output") or {}).get("message") or {"content": []}
        resp = LLMResponse(stop_reason=r.get("stopReason", ""), latency_s=time.time() - t0)
        texts, reasons = [], []
        for b in msg.get("content", []):
            if "text" in b:
                texts.append(b["text"])
            elif "toolUse" in b:
                tu = b["toolUse"]
                args = tu.get("input")
                resp.tool_calls.append({"id": tu["toolUseId"], "name": tu.get("name", ""),
                                        "args": parse_tool_args(args),
                                        "raw_args": json.dumps(args, ensure_ascii=False) if not isinstance(args, str) else args})
            elif "reasoningContent" in b:
                rt = (b["reasoningContent"].get("reasoningText") or {}).get("text")
                if rt:
                    reasons.append(rt)
        resp.text, resp.reasoning = "\n".join(texts), "\n".join(reasons)
        u = r.get("usage") or {}
        resp.usage = {"input_tokens": u.get("inputTokens", 0), "output_tokens": u.get("outputTokens", 0),
                      "total_tokens": u.get("totalTokens", 0),
                      "cache_read_input_tokens": u.get("cacheReadInputTokens", 0),
                      "cache_write_input_tokens": u.get("cacheWriteInputTokens", 0)}
        resp.raw = {"converse": msg.get("content", [])}
        return resp


def _converse_reasoning_fields(reasoning: Optional[dict]) -> Optional[dict]:
    """configs/models.yaml convention (shared with wowbench.adapters): reasoning.additional_fields (or
    reasoning.additional_model_request_fields) is passed to Converse as additionalModelRequestFields."""
    if not reasoning or not isinstance(reasoning, dict):
        return None
    for k in ("additional_model_request_fields", "additional_fields", "additionalModelRequestFields"):
        if reasoning.get(k):
            return reasoning[k]
    return None


# ----------------------------------------------------------------------------
# Bedrock Mantle (OpenAI-compatible)
# ----------------------------------------------------------------------------
class _MantleBase(BaseClient):
    def __init__(self, model_cfg: dict):
        super().__init__(model_cfg)
        if model_cfg.get("base_url"):
            self._bases = [model_cfg["base_url"]]
        elif model_cfg.get("base_path"):
            self._bases = [f"https://bedrock-mantle.{self.region}.api.aws{model_cfg['base_path']}"]
        else:
            self._bases = [b.format(region=self.region) for b in MANTLE_BASE_URLS]
            if self.family == "gpt":           # frontier GPT models live on the /openai/v1 route
                self._bases.reverse()
        self._base_idx = 0
        self._client = None

    @property
    def base_url(self) -> str:
        return self._bases[self._base_idx]

    def _c(self):
        if self._client is None:
            from aws_bedrock_token_generator import provide_token
            from openai import OpenAI
            self._client = OpenAI(base_url=self.base_url, api_key=provide_token(region=self.region),
                                  max_retries=0, timeout=self.timeout_s)
        return self._client

    def refresh_auth(self) -> None:
        self._client = None

    def on_fatal(self, message: str) -> bool:
        low = message.lower()
        route_problem = ("route" in low or "does not exist" in low or "not found" in low or "404" in low
                         or "does not support the '/v1/" in low)
        if route_problem and self._base_idx + 1 < len(self._bases):
            self._base_idx += 1
            self._client = None
            return True
        return False

    def _effort(self) -> Optional[str]:
        r = self.reasoning
        if isinstance(r, dict):
            return r.get("effort") or r.get("reasoning_effort")
        if isinstance(r, str):
            return r
        return None


class MantleChatClient(_MantleBase):
    api = "mantle_chat"

    def render(self, system: str, history: list[dict]) -> list[dict]:
        out: list[dict] = []
        if system:
            out.append({"role": "system", "content": system})

        def user(text: str, images: list[Img]):
            live = [i for i in images if i.live]
            if live:
                parts = [{"type": "text", "text": text or "(image)"}]
                parts += [{"type": "image_url", "image_url": {"url": _data_url(i)}} for i in live]
                out.append({"role": "user", "content": parts})
            else:
                out.append({"role": "user", "content": text or "(empty)"})

        for m in history:
            if m["role"] == "user":
                user(m.get("text", ""), m.get("images", []))
            elif m["role"] == "assistant":
                a: dict[str, Any] = {"role": "assistant", "content": m.get("text") or None}
                if m.get("tool_calls"):
                    a["tool_calls"] = [{"id": tc["id"], "type": "function",
                                        "function": {"name": tc["name"],
                                                     "arguments": _args_json(tc)}}
                                       for tc in m["tool_calls"]]
                elif not a["content"]:
                    a["content"] = "(no output)"
                out.append(a)
            else:
                follow: list[Img] = []
                for r in m["results"]:
                    out.append({"role": "tool", "tool_call_id": r["id"], "content": r.get("text") or "(no output)"})
                    follow += [i for i in r.get("images", []) if i.live]
                if follow:
                    user("Image(s) returned by view_image: " + ", ".join(i.path for i in follow), follow)
                if m.get("extra_text"):
                    user(m["extra_text"], [])
        return out

    def complete(self, system, history, tools):
        kwargs: dict[str, Any] = {"model": self.model_id, "messages": self.render(system, history),
                                  self.cfg.get("max_tokens_param") or "max_completion_tokens": self.max_tokens}
        if tools:
            kwargs["tools"] = [{"type": "function", "function": {"name": t["name"], "description": t["description"],
                                                                 "parameters": t["parameters"]}} for t in tools]
        if self._effort():
            kwargs["reasoning_effort"] = self._effort()
        extra_body = (self.reasoning or {}).get("extra_body") if isinstance(self.reasoning, dict) else None
        if extra_body:
            kwargs["extra_body"] = extra_body
        if self.cfg.get("temperature") is not None:
            kwargs["temperature"] = self.cfg["temperature"]
        t0 = time.time()
        r = self._c().chat.completions.create(**kwargs)
        resp = LLMResponse(latency_s=time.time() - t0)
        if not r.choices:
            return resp
        ch = r.choices[0]
        msg = ch.message
        resp.stop_reason = ch.finish_reason or ""
        resp.text = msg.content or ""
        extra = getattr(msg, "model_extra", None) or {}
        resp.reasoning = str(extra.get("reasoning") or extra.get("reasoning_content") or "")
        for tc in (msg.tool_calls or []):
            raw_args = tc.function.arguments or ""
            args = parse_tool_args(raw_args)
            resp.tool_calls.append({"id": tc.id or f"call_{len(resp.tool_calls)}", "name": tc.function.name or "",
                                    "args": args, "raw_args": raw_args})
        if r.usage:
            u = r.usage
            resp.usage = {"input_tokens": u.prompt_tokens or 0, "output_tokens": u.completion_tokens or 0,
                          "total_tokens": u.total_tokens or 0}
            det = getattr(u, "completion_tokens_details", None)
            if det is not None and getattr(det, "reasoning_tokens", None):
                resp.usage["reasoning_tokens"] = det.reasoning_tokens
        return resp


class MantleResponsesClient(_MantleBase):
    api = "mantle_responses"

    def __init__(self, model_cfg: dict):
        super().__init__(model_cfg)
        self.images_in_tool_result = bool(model_cfg.get("images_in_tool_result", True))
        self.image_detail = model_cfg.get("image_detail", "high")

    def _img(self, i: Img) -> dict:
        return {"type": "input_image", "image_url": _data_url(i), "detail": self.image_detail}

    def render(self, history: list[dict]) -> list[dict]:
        out: list[dict] = []

        def user(text: str, images: list[Img]):
            content = [{"type": "input_text", "text": text or "(empty)"}]
            content += [self._img(i) for i in images if i.live]
            out.append({"role": "user", "content": content})

        for m in history:
            if m["role"] == "user":
                user(m.get("text", ""), m.get("images", []))
            elif m["role"] == "assistant":
                raw = (m.get("raw") or {}).get("responses")
                if raw:
                    out.extend(raw)
                    continue
                if (m.get("text") or "").strip():
                    out.append({"role": "assistant", "content": [{"type": "output_text", "text": m["text"]}]})
                for tc in m.get("tool_calls", []):
                    out.append({"type": "function_call", "call_id": tc["id"], "name": tc["name"],
                                "arguments": _args_json(tc)})
                if not (m.get("text") or "").strip() and not m.get("tool_calls"):
                    out.append({"role": "assistant", "content": [{"type": "output_text", "text": "(no output)"}]})
            else:
                follow: list[Img] = []
                for r in m["results"]:
                    live = [i for i in r.get("images", []) if i.live]
                    if live and self.images_in_tool_result:
                        output: Any = [{"type": "input_text", "text": r.get("text") or "(image)"}] + [self._img(i) for i in live]
                    else:
                        output = r.get("text") or "(no output)"
                        follow += live
                    out.append({"type": "function_call_output", "call_id": r["id"], "output": output})
                if follow:
                    user("Image(s) returned by view_image: " + ", ".join(i.path for i in follow), follow)
                if m.get("extra_text"):
                    user(m["extra_text"], [])
        return out

    def complete(self, system, history, tools):
        kwargs: dict[str, Any] = {"model": self.model_id, "input": self.render(history),
                                  "max_output_tokens": self.max_tokens, "store": False}
        if system:
            kwargs["instructions"] = system
        if tools:
            kwargs["tools"] = [{"type": "function", "name": t["name"], "description": t["description"],
                                "parameters": t["parameters"]} for t in tools]
        if isinstance(self.reasoning, dict) and self.reasoning.get("effort"):
            kwargs["reasoning"] = {k: v for k, v in self.reasoning.items() if k in ("effort", "summary") and v}
        t0 = time.time()
        r = self._c().responses.create(**kwargs)
        resp = LLMResponse(latency_s=time.time() - t0)
        items = []
        texts, reasons = [], []
        for o in r.output or []:
            d = o.model_dump(exclude_none=True)
            d.pop("status", None)
            items.append(d)
            if o.type == "message":
                for c in o.content or []:
                    if getattr(c, "type", "") == "output_text":
                        texts.append(c.text)
                    elif getattr(c, "type", "") == "refusal":
                        texts.append(getattr(c, "refusal", ""))
                        resp.stop_reason = "refusal"
            elif o.type == "function_call":
                raw_args = o.arguments or ""
                args = parse_tool_args(raw_args)
                resp.tool_calls.append({"id": o.call_id, "name": o.name or "", "args": args, "raw_args": raw_args})
            elif o.type == "reasoning":
                for s in getattr(o, "summary", None) or []:
                    if getattr(s, "text", None):
                        reasons.append(s.text)
        resp.text, resp.reasoning = "\n".join(texts), "\n".join(reasons)
        if not resp.stop_reason:
            if r.status == "incomplete":
                det = getattr(r, "incomplete_details", None)
                resp.stop_reason = "max_tokens" if det and getattr(det, "reason", "") == "max_output_tokens" else "incomplete"
            else:
                resp.stop_reason = "tool_calls" if resp.tool_calls else "stop"
        if r.usage:
            u = r.usage
            resp.usage = {"input_tokens": u.input_tokens or 0, "output_tokens": u.output_tokens or 0,
                          "total_tokens": u.total_tokens or 0}
            det = getattr(u, "output_tokens_details", None)
            if det is not None and getattr(det, "reasoning_tokens", None):
                resp.usage["reasoning_tokens"] = det.reasoning_tokens
            idet = getattr(u, "input_tokens_details", None)
            if idet is not None and getattr(idet, "cached_tokens", None):
                resp.usage["cache_read_input_tokens"] = idet.cached_tokens
        resp.raw = {"responses": items}
        return resp


def make_client(model_cfg: dict, api: Optional[str] = None) -> BaseClient:
    api = api or model_cfg.get("api") or "converse"
    if api == "converse":
        return ConverseClient(model_cfg)
    if api == "mantle_chat":
        return MantleChatClient(model_cfg)
    if api == "mantle_responses":
        return MantleResponsesClient(model_cfg)
    if api == "openai_chat":                   # self-hosted / generic OpenAI-compatible server (llm_openai.py)
        from .llm_openai import OpenAIChatClient
        return OpenAIChatClient(model_cfg)
    raise ValueError(f"unknown api {api!r} (expected converse | mantle_chat | mantle_responses | openai_chat)")


# ----------------------------------------------------------------------------
# retry wrapper
# ----------------------------------------------------------------------------
def call_with_retry(client: BaseClient, system: str, history: list[dict], tools: Optional[list[dict]], *,
                    on_event: Optional[Callable[[dict], None]] = None,
                    sleep: Callable[[float], None] = time.sleep,
                    throttle_budget_s: float = THROTTLE_BUDGET_S) -> tuple[LLMResponse, float]:
    """Call the model; back off on throttling / transient failures. Returns (response, seconds spent waiting).
    Raises LLMError for everything the caller has to handle (context, image, fatal, exhausted retries)."""
    waited, attempt, transient, auth = 0.0, 0, 0, 0
    while True:
        attempt += 1
        try:
            return client.complete(system, history, tools), waited
        except LLMError:
            raise
        except Exception as e:  # noqa: BLE001 - classified below
            kind, msg = classify_error(e)
            if on_event:
                on_event({"type": "llm_error", "kind": kind, "attempt": attempt, "error": msg[:2000]})
            if kind == "auth":
                auth += 1
                if auth > 3:
                    raise LLMError("fatal", msg)
                client.refresh_auth()
                continue
            if kind == "throttle":
                if waited >= throttle_budget_s:
                    raise LLMError("throttle_exhausted", msg)
                delay = min(60.0, 2.0 * (2 ** min(attempt - 1, 6))) * (0.5 + random.random())
                delay = min(delay, max(throttle_budget_s - waited, 1.0))
            elif kind == "transient":
                transient += 1
                if transient >= TRANSIENT_MAX_ATTEMPTS:
                    raise LLMError("transient_exhausted", msg)
                delay = min(30.0, 2.0 * (2 ** (transient - 1))) * (0.5 + random.random())
            else:
                if kind == "fatal" and client.on_fatal(msg):
                    if on_event:
                        on_event({"type": "endpoint_switch", "base_url": getattr(client, "base_url", None)})
                    continue
                raise LLMError(kind, msg)
            sleep(delay)
            waited += delay
