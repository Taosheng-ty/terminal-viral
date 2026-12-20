"""Adapter interface shared by all model backends.

An adapter turns (system prompt, ordered content parts) into ONE provider
request and returns a GenResult. Adapters never see Instance objects, ground
truth or source metadata: evaluate.py hands them only what was built from
schema.to_payload().
"""
from __future__ import annotations

import os
import random
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

DEFAULT_MAX_OUTPUT_TOKENS = 16000
DEFAULT_TIMEOUT_S = 900          # single HTTP call read timeout (reasoning models are slow)
DEFAULT_RETRY_CAP_S = 1800       # keep retrying throttling for up to 30 minutes
DEFAULT_MAX_TRANSIENT = 8        # attempts for 5xx / connection errors
DEFAULT_MAX_TIMEOUTS = 2         # attempts for read timeouts


@dataclass
class Part:
    """One piece of user content, in order."""
    kind: str                      # text | image | video | audio
    text: Optional[str] = None
    data: Optional[bytes] = None
    fmt: Optional[str] = None      # png | jpeg | gif | webp | mp4 | mov | webm | mkv | wav | mp3 | flac | ogg ...

    @staticmethod
    def t(text: str) -> "Part":
        return Part("text", text=text)


@dataclass
class GenResult:
    text: str = ""
    reasoning: str = ""            # visible reasoning/thinking content, kept apart from the answer text
    usage: dict[str, Any] = field(default_factory=dict)
    raw: Any = None                # provider response (JSON-able, big blobs trimmed)
    stop_reason: Optional[str] = None
    refusal: bool = False          # provider-level refusal / content filter
    tool_calls: list[dict[str, Any]] = field(default_factory=list)


class AdapterError(Exception):
    """Base class."""


class ThrottledError(AdapterError):
    """Rate limit / capacity. Never a model error: retried until the long cap."""


class TransientError(AdapterError):
    """5xx, dropped connection, expired token. Retried a bounded number of times."""


class CallTimeout(AdapterError):
    """The call did not return within the timeout (after retries)."""


class FatalModelError(AdapterError):
    """Request rejected (validation, access denied, unknown model). Not retried."""


class UnsupportedInputError(FatalModelError):
    """The provider rejected a content type (e.g. video block on an image-only model)."""


_sem_lock = threading.Lock()
_semaphores: dict[str, threading.BoundedSemaphore] = {}


def model_semaphore(key: str, limit: int) -> threading.BoundedSemaphore:
    with _sem_lock:
        if key not in _semaphores:
            _semaphores[key] = threading.BoundedSemaphore(max(1, int(limit)))
        return _semaphores[key]


def call_with_retry(fn: Callable[[], GenResult], cfg: dict, sleep: Callable[[float], None] = time.sleep) -> GenResult:
    """Run fn with exponential backoff. Throttling retries until cfg['retry_cap_s'].
    Retry accounting is added to result.usage (n_retries, n_throttled, retry_wait_s)."""
    cap = float(cfg.get("retry_cap_s", DEFAULT_RETRY_CAP_S))
    max_transient = int(cfg.get("max_transient_attempts", DEFAULT_MAX_TRANSIENT))
    max_timeouts = int(cfg.get("max_timeout_attempts", DEFAULT_MAX_TIMEOUTS))
    max_sleep = float(cfg.get("max_backoff_s", 60))
    t0 = time.time()
    n_throttle = n_transient = n_timeout = 0
    waited = 0.0
    while True:
        try:
            res = fn()
            res.usage.setdefault("n_throttled", n_throttle)
            res.usage.setdefault("n_retries", n_throttle + n_transient + n_timeout)
            res.usage.setdefault("retry_wait_s", round(waited, 2))
            return res
        except ThrottledError as e:
            n_throttle += 1
            if time.time() - t0 > cap:
                raise CallTimeout(f"still throttled after {cap:.0f}s and {n_throttle} attempts: {e}") from e
            delay = min(max_sleep, 2.0 * (2 ** min(n_throttle - 1, 6)))
        except CallTimeout as e:
            n_timeout += 1
            if n_timeout >= max_timeouts:
                raise CallTimeout(f"timed out {n_timeout}x: {e}") from e
            delay = 5.0
        except TransientError as e:
            n_transient += 1
            if n_transient >= max_transient or time.time() - t0 > cap:
                raise FatalModelError(f"transient error persisted after {n_transient} attempts: {e}") from e
            delay = min(max_sleep, 1.0 * (2 ** (n_transient - 1)))
        delay = delay * (0.5 + random.random() / 2)   # jitter
        waited += delay
        sleep(delay)


class Adapter:
    """Base adapter. Subclasses implement _call (one attempt, raising the errors above)."""
    api = "base"

    def generate(self, system: Optional[str], parts: list[Part], cfg: dict,
                 tools: Optional[list[dict]] = None, meta: Optional[dict] = None) -> GenResult:
        """system: system prompt or None. parts: ordered user content.
        cfg: the model's entry from models.yaml (+ model_key).
        tools: optional neutral tool specs [{name, description, parameters(JSON schema)}].
        meta: bookkeeping only (instance_id, pathway). MUST NOT be placed in the request."""
        key = cfg.get("model_key") or cfg.get("model_id", "?")
        sem = model_semaphore(key, int(os.environ.get("WOWBENCH_MODEL_CONCURRENCY") or cfg.get("concurrency", 4)))
        with sem:
            t0 = time.time()
            res = call_with_retry(lambda: self._call(system, parts, cfg, tools), cfg)
            res.usage.setdefault("wall_s", round(time.time() - t0, 2))
            return res

    def _call(self, system: Optional[str], parts: list[Part], cfg: dict, tools: Optional[list[dict]]) -> GenResult:
        raise NotImplementedError


def merge_system(system: Optional[str], parts: list[Part], cfg: dict) -> tuple[Optional[str], list[Part]]:
    """For models without a system role, prepend the system prompt to the user content."""
    if system and cfg.get("system_prompt", True) is False:
        return None, [Part.t(system)] + list(parts)
    return system, parts
