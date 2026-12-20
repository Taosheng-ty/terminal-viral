"""Model adapters. get_adapter(cfg) dispatches on cfg['api']."""
from __future__ import annotations

from .base import (Adapter, AdapterError, CallTimeout, FatalModelError, GenResult, Part, ThrottledError,
                   TransientError, UnsupportedInputError)

_cache: dict[str, Adapter] = {}


def get_adapter(cfg: dict) -> Adapter:
    api = cfg.get("api")
    if api not in _cache:
        if api == "converse":
            from .bedrock_converse import BedrockConverseAdapter as C
        elif api == "pegasus_invoke":
            from .bedrock_converse import BedrockPegasusAdapter as C
        elif api == "mantle_chat":
            from .mantle import MantleChatAdapter as C
        elif api == "mantle_responses":
            from .mantle import MantleResponsesAdapter as C
        elif api == "mock":
            from .mock import MockAdapter as C
        else:
            raise ValueError(f"unknown adapter api {api!r}")
        _cache[api] = C()
    return _cache[api]


__all__ = ["Adapter", "AdapterError", "CallTimeout", "FatalModelError", "GenResult", "Part", "ThrottledError",
           "TransientError", "UnsupportedInputError", "get_adapter"]
