"""Shared constants and facade lookup helpers for ``tokensafe.proxy_pkg``."""

import os
import sys
from typing import Any

BASE_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

DEFAULT_PORT = 8765
DEFAULT_UPSTREAM = "https://api.openai.com"
_SELF_PORTS = {DEFAULT_PORT}
_LOOPBACK_ORIGIN_HOSTS = frozenset({"127.0.0.1", "localhost", "0.0.0.0", "::1", "[::1]"})


def fget(name: str, fallback: Any) -> Any:
    """Resolve ``name`` through the ``tokensafe.proxy`` facade so monkeypatches apply."""
    mod = sys.modules.get("tokensafe.proxy")
    if mod is not None and name in mod.__dict__:
        return mod.__dict__[name]
    return fallback


def fset(name: str, value: Any) -> None:
    """Propagate mutable state updates back onto the ``tokensafe.proxy`` facade."""
    mod = sys.modules.get("tokensafe.proxy")
    if mod is not None:
        mod.__dict__[name] = value
