"""Bedrock adapters: Converse API (most models) and Pegasus InvokeModel (TwelveLabs video)."""
from __future__ import annotations

import base64
import json
import threading
from typing import Any, Optional

from .base import (Adapter, CallTimeout, DEFAULT_MAX_OUTPUT_TOKENS, DEFAULT_TIMEOUT_S, FatalModelError, GenResult,
                   Part, ThrottledError, TransientError, UnsupportedInputError, merge_system)

_THROTTLE_CODES = {"ThrottlingException", "TooManyRequestsException", "ServiceUnavailableException",
                   "ModelNotReadyException", "ServiceQuotaExceededException", "LimitExceededException"}
_TRANSIENT_CODES = {"InternalServerException", "InternalFailure", "ModelErrorException", "ModelStreamErrorException",
                    "RequestTimeout", "RequestTimeoutException", "BadGateway", "502", "503", "500"}
_TIMEOUT_CODES = {"ModelTimeoutException"}

_clients: dict[tuple, Any] = {}
_clients_lock = threading.Lock()


def runtime_client(region: str, timeout_s: float):
    import boto3
    from botocore.config import Config
    key = (region, int(timeout_s))
    with _clients_lock:
        if key not in _clients:
            _clients[key] = boto3.client(
                "bedrock-runtime", region_name=region,
                config=Config(read_timeout=timeout_s, connect_timeout=30, retries={"max_attempts": 1},
                              max_pool_connections=64))
        return _clients[key]


def classify_boto_error(e: Exception) -> Exception:
    """Map a boto/botocore exception onto the adapter error taxonomy."""
    from botocore.exceptions import (ClientError, ConnectionError as BotoConnErr, ConnectTimeoutError,
                                     ReadTimeoutError)
    msg = str(e)
    if isinstance(e, (ReadTimeoutError, ConnectTimeoutError)):
        return CallTimeout(msg)
    if isinstance(e, ClientError):
        code = e.response.get("Error", {}).get("Code", "")
        http = e.response.get("ResponseMetadata", {}).get("HTTPStatusCode", 0)
        if code in _THROTTLE_CODES or http == 429:
            return ThrottledError(f"{code}: {msg}")
        if code in _TIMEOUT_CODES:
            return CallTimeout(f"{code}: {msg}")
        if code in _TRANSIENT_CODES or http >= 500:
            return TransientError(f"{code}: {msg}")
        low = msg.lower()
        if code == "ValidationException" and ("content block" in low and "support" in low
                                              or "doesn't support" in low and ("video" in low or "audio" in low or "image" in low)):
            return UnsupportedInputError(f"{code}: {msg}")
        if code == "ExpiredTokenException":
            return TransientError(f"{code}: {msg}")
        return FatalModelError(f"{code}: {msg}")
    if isinstance(e, BotoConnErr):
        return TransientError(msg)
    return FatalModelError(f"{type(e).__name__}: {msg}")


def _strip_bytes(obj: Any) -> Any:
    """Make a provider response JSON-able and small (drop binary / signatures)."""
    if isinstance(obj, dict):
        return {k: _strip_bytes(v) for k, v in obj.items() if k not in ("ResponseMetadata",)}
    if isinstance(obj, list):
        return [_strip_bytes(v) for v in obj]
    if isinstance(obj, (bytes, bytearray)):
        return f"<{len(obj)} bytes>"
    if isinstance(obj, str) and len(obj) > 20000:
        return obj[:20000] + f"...<{len(obj)} chars>"
    return obj


def to_converse_content(parts: list[Part]) -> list[dict]:
    out = []
    for p in parts:
        if p.kind == "text":
            out.append({"text": p.text or ""})
        elif p.kind in ("image", "video", "audio"):
            out.append({p.kind: {"format": p.fmt, "source": {"bytes": p.data}}})
        else:
            raise FatalModelError(f"unknown part kind {p.kind}")
    return out


class BedrockConverseAdapter(Adapter):
    api = "converse"

    def build_request(self, system: Optional[str], parts: list[Part], cfg: dict, tools: Optional[list[dict]]) -> dict:
        system, parts = merge_system(system, parts, cfg)
        req: dict[str, Any] = {
            "modelId": cfg["model_id"],
            "messages": [{"role": "user", "content": to_converse_content(parts)}],
        }
        inf: dict[str, Any] = {}
        if not cfg.get("omit_max_tokens"):
            inf["maxTokens"] = int(cfg.get("max_output_tokens", DEFAULT_MAX_OUTPUT_TOKENS))
        if cfg.get("temperature") is not None:
            inf["temperature"] = cfg["temperature"]
        if inf:
            req["inferenceConfig"] = inf
        if system:
            req["system"] = [{"text": system}]
        r = cfg.get("reasoning") or {}
        extra = r.get("additional_model_request_fields") or r.get("additional_fields")
        if extra:
            req["additionalModelRequestFields"] = extra
        if tools:
            req["toolConfig"] = {"tools": [{"toolSpec": {"name": t["name"], "description": t.get("description", ""),
                                                         "inputSchema": {"json": t["parameters"]}}} for t in tools]}
        return req

    def _call(self, system, parts, cfg, tools) -> GenResult:
        client = runtime_client(cfg.get("region", "us-west-2"), cfg.get("timeout_s", DEFAULT_TIMEOUT_S))
        req = self.build_request(system, parts, cfg, tools)
        try:
            resp = client.converse(**req)
        except Exception as e:  # noqa: BLE001
            raise classify_boto_error(e) from e
        texts, reasoning, tool_calls = [], [], []
        redacted = 0
        for blk in (resp.get("output", {}).get("message", {}) or {}).get("content", []) or []:
            if "text" in blk:
                texts.append(blk["text"])
            elif "reasoningContent" in blk:
                rc = blk["reasoningContent"]
                if "reasoningText" in rc:
                    reasoning.append(rc["reasoningText"].get("text", ""))
                else:
                    redacted += 1
            elif "toolUse" in blk:
                tool_calls.append({"name": blk["toolUse"].get("name"), "input": blk["toolUse"].get("input")})
        usage = dict(resp.get("usage", {}))
        usage["latency_ms"] = resp.get("metrics", {}).get("latencyMs")
        if redacted:
            usage["redacted_reasoning_blocks"] = redacted
        stop = resp.get("stopReason")
        raw = _strip_bytes(resp)
        for blk in raw.get("output", {}).get("message", {}).get("content", []) or []:
            rc = blk.get("reasoningContent") if isinstance(blk, dict) else None
            if rc:  # signatures / encrypted reasoning are useless noise in logs
                if "redactedContent" in rc:
                    rc["redactedContent"] = "<redacted>"
                if "reasoningText" in rc:
                    rc["reasoningText"].pop("signature", None)
        return GenResult(text="\n".join(t for t in texts if t), reasoning="\n".join(reasoning), usage=usage, raw=raw,
                         stop_reason=stop, refusal=stop in ("content_filtered", "guardrail_intervened", "refusal"),
                         tool_calls=tool_calls)


class BedrockPegasusAdapter(Adapter):
    """TwelveLabs Pegasus via InvokeModel: exactly one video plus a text prompt."""
    api = "pegasus_invoke"

    def _call(self, system, parts, cfg, tools) -> GenResult:
        vids = [p for p in parts if p.kind == "video"]
        others = [p for p in parts if p.kind not in ("video", "text")]
        if len(vids) != 1 or others:
            raise UnsupportedInputError("Pegasus needs exactly one video and text only")
        prompt = "\n\n".join(([system] if system else []) + [p.text for p in parts if p.kind == "text" and p.text])
        body: dict[str, Any] = {"inputPrompt": prompt,
                                "mediaSource": {"base64String": base64.b64encode(vids[0].data).decode()}}
        if cfg.get("max_output_tokens"):
            body["maxOutputTokens"] = int(cfg["max_output_tokens"])
        if cfg.get("temperature") is not None:
            body["temperature"] = cfg["temperature"]
        client = runtime_client(cfg.get("region", "us-west-2"), cfg.get("timeout_s", DEFAULT_TIMEOUT_S))
        try:
            resp = client.invoke_model(modelId=cfg["model_id"], body=json.dumps(body))
            data = json.loads(resp["body"].read())
        except Exception as e:  # noqa: BLE001
            raise classify_boto_error(e) from e
        return GenResult(text=data.get("message", "") or "", usage={}, raw=_strip_bytes(data),
                         stop_reason=data.get("finishReason"))
