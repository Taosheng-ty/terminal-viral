"""Deterministic offline mock model for tests. Never touches the network.

cfg["mock"] = {"mode": ..., ...}
  constant   -> always answers cfg["mock"]["answer"] (default "42")
  random     -> picks a choice letter (seeded by the request content), or a small integer
  invalid    -> prose without a FINAL ANSWER line
  abstain    -> FINAL ANSWER: ABSTAIN
  refusal    -> provider-level refusal
  error      -> raises FatalModelError
  timeout    -> raises CallTimeout
  throttle   -> raises ThrottledError for the first cfg["mock"]["fail_times"] calls, then answers
  oracle     -> looks up the answer in MockAdapter.oracle[instance_id]. The oracle is a side channel
                filled ONLY by tests; it is not part of the request, so it cannot leak to real models.
Any mode accepts "delay_s" (sleep before answering) to simulate a slow model.
Every request the mock receives is appended to MockAdapter.requests for leakage inspection.
"""
from __future__ import annotations

import hashlib
import random
import re
import threading
import time
from typing import Any

from .base import Adapter, CallTimeout, FatalModelError, GenResult, ThrottledError, call_with_retry


class MockAdapter(Adapter):
    api = "mock"
    requests: list[dict[str, Any]] = []      # everything "sent" (system, parts, tools) - no meta
    oracle: dict[str, str] = {}              # tests only
    calls: dict[str, int] = {}
    _lock = threading.Lock()

    @classmethod
    def reset(cls) -> None:
        with cls._lock:
            cls.requests = []
            cls.oracle = {}
            cls.calls = {}

    def generate(self, system, parts, cfg, tools=None, meta=None) -> GenResult:
        mock = cfg.get("mock") or {}
        mode = mock.get("mode", "constant")
        key = cfg.get("model_key", "mock")
        iid = (meta or {}).get("instance_id", "")
        with self._lock:
            MockAdapter.requests.append({"model_key": key, "system": system, "parts": list(parts), "tools": tools})
        usage = {"inputTokens": sum(len(p.text or "") for p in parts) // 4, "outputTokens": 5, "mock": True}

        def ok(ans: str) -> GenResult:
            return GenResult(text=f"Mock reasoning.\nFINAL ANSWER: {ans}", usage=dict(usage), raw={"mock": mode},
                             stop_reason="end_turn")

        def attempt() -> GenResult:
            if mock.get("delay_s"):
                time.sleep(float(mock["delay_s"]))
            with self._lock:
                n = MockAdapter.calls[key + "|" + iid] = MockAdapter.calls.get(key + "|" + iid, 0) + 1
            if mode == "error":
                raise FatalModelError("mock error")
            if mode == "timeout":
                raise CallTimeout("mock timeout")
            if mode == "throttle" and n <= int(mock.get("fail_times", 1)):
                raise ThrottledError("mock throttle")
            if mode == "invalid":
                return GenResult(text="I think it is probably something, hard to say.", usage=dict(usage),
                                 raw={"mock": mode}, stop_reason="end_turn")
            if mode == "abstain":
                return ok("ABSTAIN")
            if mode == "refusal":
                return GenResult(text="I can't help with that.", usage=dict(usage), raw={"mock": mode},
                                 stop_reason="refusal", refusal=True)
            if mode == "oracle":
                if iid not in MockAdapter.oracle:
                    return GenResult(text="no oracle entry", usage=dict(usage), raw={"mock": mode},
                                     stop_reason="end_turn")
                return ok(MockAdapter.oracle[iid])
            if mode == "random":
                h = hashlib.sha256()
                for p in parts:
                    h.update((p.text or "").encode())
                    h.update(hashlib.sha256(p.data or b"").digest())
                rng = random.Random(int(h.hexdigest()[:12], 16) + int(mock.get("seed", 0)))
                text = "\n".join(p.text or "" for p in parts)
                letters = re.findall(r"^([A-Z])\. ", text, flags=re.M)
                return ok(rng.choice(letters) if letters else str(rng.randint(0, 9)))
            return ok(str(mock.get("answer", "42")))

        return call_with_retry(attempt, cfg)
