"""OpenAI-compatible chat client for self-hosted servers (vLLM, SGLang, ...) and any other /v1/chat/completions
endpoint that is not Bedrock Mantle.

Catalog entry (configs/models.yaml):

    qwen4-35b-a3b:
      family: open
      api: openai_chat
      model_id: Qwen4-35B-A3B-FP8            # the `model` field sent to the server (served-model-name)
      base_url: http://127.0.0.1:8401/v1
      api_key_env: OPENAI_COMPAT_API_KEY     # optional; default OPENAI_COMPAT_API_KEY, falls back to "EMPTY"
      modalities: [image]
      tool_use: true
      max_output_tokens: 16000
      context_window: 262144
      reasoning:                             # optional, all keys optional
        effort: high                         # -> reasoning_effort
        extra_body: {chat_template_kwargs: {enable_thinking: true}}
        replay: true                         # send reasoning_content back on assistant turns (needed by some
                                             #  interleaved-thinking templates); default false
      max_tokens_param: max_tokens           # default max_tokens (vLLM accepts both)

Same neutral-history rendering and LLMResponse/LLMError contract as MantleChatClient, so episode.py's error
classification and fallback-to-text-protocol work unchanged. Images go as data URLs in user content; images that
come back from a tool call are sent as a follow-up user message (the chat API has no image slot in tool results).
"""
from __future__ import annotations

import json
import os
import time
from typing import Any, Optional

from .llm import BaseClient, Img, LLMResponse, _args_json, _data_url, parse_tool_args

DEFAULT_API_KEY_ENV = "OPENAI_COMPAT_API_KEY"
DEFAULT_LOCAL_KEY = "EMPTY"


class OpenAIChatClient(BaseClient):
    api = "openai_chat"

    def __init__(self, model_cfg: dict):
        super().__init__(model_cfg)
        self.base_url = (model_cfg.get("base_url") or "http://127.0.0.1:8000/v1").rstrip("/")
        self.api_key_env = model_cfg.get("api_key_env") or DEFAULT_API_KEY_ENV
        self.image_detail = model_cfg.get("image_detail")          # None = do not send the field
        self._client = None

    # -- auth / transport --------------------------------------------------
    def api_key(self) -> str:
        return os.environ.get(self.api_key_env) or self.cfg.get("api_key") or DEFAULT_LOCAL_KEY

    def _c(self):
        if self._client is None:
            from openai import OpenAI
            self._client = OpenAI(base_url=self.base_url, api_key=self.api_key(), max_retries=0, timeout=self.timeout_s)
        return self._client

    def refresh_auth(self) -> None:
        self._client = None

    # -- reasoning options ---------------------------------------------------
    def _effort(self) -> Optional[str]:
        r = self.reasoning
        if isinstance(r, dict):
            return r.get("effort") or r.get("reasoning_effort")
        if isinstance(r, str):
            return r
        return None

    def _extra_body(self) -> Optional[dict]:
        if isinstance(self.reasoning, dict) and isinstance(self.reasoning.get("extra_body"), dict):
            body = dict(self.reasoning["extra_body"])
        else:
            body = {}
        if isinstance(self.cfg.get("extra_body"), dict):
            body.update(self.cfg["extra_body"])
        return body or None

    def _replay_reasoning(self) -> bool:
        return bool(isinstance(self.reasoning, dict) and self.reasoning.get("replay"))

    # -- rendering -----------------------------------------------------------
    def _img(self, i: Img) -> dict:
        url: dict[str, Any] = {"url": _data_url(i)}
        if self.image_detail:
            url["detail"] = self.image_detail
        return {"type": "image_url", "image_url": url}

    def render(self, system: str, history: list[dict]) -> list[dict]:
        out: list[dict] = []
        if system:
            out.append({"role": "system", "content": system})

        def user(text: str, images: list[Img]):
            live = [i for i in images if i.live]
            if live:
                parts: list[dict] = [{"type": "text", "text": text or "(image)"}]
                parts += [self._img(i) for i in live]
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
                                        "function": {"name": tc["name"], "arguments": _args_json(tc)}}
                                       for tc in m["tool_calls"]]
                elif not a["content"]:
                    a["content"] = "(no output)"
                raw = (m.get("raw") or {}).get("openai_chat") or {}
                if self._replay_reasoning() and raw.get("reasoning_content"):
                    a["reasoning_content"] = raw["reasoning_content"]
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

    # -- call ------------------------------------------------------------------
    def complete(self, system, history, tools):
        kwargs: dict[str, Any] = {"model": self.model_id, "messages": self.render(system, history),
                                  self.cfg.get("max_tokens_param") or "max_tokens": self.max_tokens}
        if tools:
            kwargs["tools"] = [{"type": "function", "function": {"name": t["name"], "description": t["description"],
                                                                 "parameters": t["parameters"]}} for t in tools]
            kwargs["tool_choice"] = "auto"
        if self._effort():
            kwargs["reasoning_effort"] = self._effort()
        extra_body = self._extra_body()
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
        reasoning = extra.get("reasoning_content") or extra.get("reasoning") or getattr(msg, "reasoning_content", None)
        if isinstance(reasoning, dict):                         # some servers nest {"content": ...}
            reasoning = reasoning.get("content") or reasoning.get("text") or json.dumps(reasoning, ensure_ascii=False)
        resp.reasoning = str(reasoning or "")
        for tc in (msg.tool_calls or []):
            fn = getattr(tc, "function", None)
            raw_args = (fn.arguments if fn is not None else "") or ""
            if not isinstance(raw_args, str):
                raw_args = json.dumps(raw_args, ensure_ascii=False)
            resp.tool_calls.append({"id": tc.id or f"call_{len(resp.tool_calls)}",
                                    "name": (fn.name if fn is not None else "") or "",
                                    "args": parse_tool_args(raw_args), "raw_args": raw_args})
        if resp.reasoning:
            resp.raw = {"openai_chat": {"reasoning_content": resp.reasoning}}
        if r.usage:
            u = r.usage
            resp.usage = {"input_tokens": u.prompt_tokens or 0, "output_tokens": u.completion_tokens or 0,
                          "total_tokens": u.total_tokens or 0}
            det = getattr(u, "completion_tokens_details", None)
            if det is not None and getattr(det, "reasoning_tokens", None):
                resp.usage["reasoning_tokens"] = det.reasoning_tokens
            pdet = getattr(u, "prompt_tokens_details", None)
            if pdet is not None and getattr(pdet, "cached_tokens", None):
                resp.usage["cache_read_input_tokens"] = pdet.cached_tokens
        return resp
