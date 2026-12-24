"""Offline test doubles for the agentic pathway: a scripted LLM client and an in-memory sandbox."""
from __future__ import annotations

import copy
from pathlib import Path
from typing import Any, Callable, Optional

from .llm import BaseClient, LLMResponse
from .sandbox import ExecResult, SandboxFile, ViewedImage, neutral_name, truncate_output

PNG_1x1 = (b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
           b"\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0\x00\x00\x03\x01\x01\x00\xc9\xfe\x92\xef\x00\x00\x00\x00IEND\xaeB`\x82")


def tool_call(name: str, _id: Optional[str] = None, **args) -> dict:
    return {"id": _id or f"call_{name}_{id(args) % 100000}", "name": name, "args": args, "raw_args": ""}


def reply(text: str = "", *calls: dict, stop: str = "end_turn", usage: Optional[dict] = None) -> LLMResponse:
    return LLMResponse(text=text, tool_calls=list(calls), stop_reason=stop,
                       usage=usage or {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15})


class ScriptedLLM(BaseClient):
    """Plays back a list of LLMResponse | Exception | callable(system, history, tools) items.
    When the script runs out, `default` (a callable or item) is used. Every call is recorded."""
    api = "scripted"

    def __init__(self, script: list, model_cfg: Optional[dict] = None, default: Any = None,
                 images_in_tool_result: bool = True):
        super().__init__(model_cfg or {"model_id": "scripted"})
        self.script = list(script)
        self.default = default
        self.images_in_tool_result = images_in_tool_result
        self.calls: list[dict] = []

    def complete(self, system, history, tools):
        self.calls.append({"system": system, "history": _snapshot(history), "tools": copy.deepcopy(tools)})
        item = self.script.pop(0) if self.script else self.default
        if item is None:
            raise AssertionError("ScriptedLLM: script exhausted")
        if callable(item) and not isinstance(item, (LLMResponse, BaseException)):
            item = item(system, history, tools)
        if isinstance(item, BaseException):
            raise item
        return copy.deepcopy(item)

    def factory(self) -> Callable[[dict, Optional[str]], "ScriptedLLM"]:
        return lambda cfg, api=None: self

    def everything_seen(self) -> str:
        """All text that ever reached the model, for leak assertions."""
        parts = []
        for c in self.calls:
            parts.append(c["system"] or "")
            parts.append(repr(c["tools"]))
            parts.append(repr(c["history"]))
        return "\n".join(parts)


def _snapshot(history: list[dict]) -> list[dict]:
    out = []
    for m in history:
        if m["role"] == "user":
            out.append({"role": "user", "text": m.get("text"), "n_images": sum(1 for i in m.get("images", []) if i.live)})
        elif m["role"] == "assistant":
            out.append({"role": "assistant", "text": m.get("text"),
                        "tool_calls": [(t["name"], copy.deepcopy(t.get("args"))) for t in m.get("tool_calls", [])]})
        else:
            out.append({"role": "tool", "extra_text": m.get("extra_text"),
                        "results": [{"name": r["name"], "text": r["text"], "is_error": r.get("is_error"),
                                     "n_images": sum(1 for i in r.get("images", []) if i.live)} for r in m["results"]]})
    return out


class FakeSandbox:
    """Drop-in for sandbox.Sandbox without Docker. `handler(command) -> str | (str, exit_code)`."""
    instances: list["FakeSandbox"] = []
    default_handler: Optional[Callable[[str], Any]] = None

    def __init__(self, inputs, *, handler: Optional[Callable[[str], Any]] = None, **kw):
        self.image = "fake-sandbox:test"
        self.cpus, self.memory, self.pids_limit = 8, "16g", 1024
        self.files = [SandboxFile(Path(p), neutral_name(i, Path(p), kind), kind, Path(p).stat().st_size)
                      for i, (p, kind) in enumerate(inputs, 1)]
        self.handler = handler or type(self).default_handler or (lambda cmd: "ok\n")
        self.commands: list[str] = []
        self.started = False
        self.closed = False
        self.start_attempts = 1
        FakeSandbox.instances.append(self)

    def start(self):
        self.started = True
        return self

    def close(self):
        self.closed = True

    def exec(self, command, timeout_s=120, *, interpreter="bash", output_limit=12000):
        self.commands.append(command)
        out = self.handler(command)
        code = 0
        if isinstance(out, tuple):
            out, code = out
        text = truncate_output(out, output_limit)
        return ExecResult(text, code, False, 0.01, len(out), len(text) != len(out))

    def read_image(self, path, max_side=1568, max_bytes=3_500_000):
        if "missing" in path:
            raise ValueError("cannot open as image: FileNotFoundError")
        return ViewedImage(PNG_1x1, "png", 1, 1, 1, 1)

    def input_listing(self):
        return [{"name": f.name, "kind": f.kind, "bytes": f.bytes} for f in self.files]
