"""One TOML reader for Python 3.10 (``tomli``) and 3.11+ (``tomllib``).

``tomllib`` arrived in 3.11; the engine still supports 3.10, so the parser is
resolved once here and every caller asks ``loads``. ``tomli`` is a hard
dependency on 3.10 only (``tomli; python_version < "3.11"``); when it is
missing, ``loads`` raises ``ImportError`` and callers keep their regex fallback.
"""

from __future__ import annotations

from typing import Any, Dict

try:  # Python 3.11+
    import tomllib as _parser
except ImportError:  # Python 3.10
    try:
        import tomli as _parser  # type: ignore[no-redef]
    except ImportError:
        _parser = None  # type: ignore[assignment]


def available() -> bool:
    """True when a TOML parser (stdlib or ``tomli``) is importable."""
    return _parser is not None


def loads(text: str) -> Dict[str, Any]:
    """Parses TOML text; raises ``ImportError`` when no parser is installed."""
    if _parser is None:
        raise ImportError("no TOML parser available (install tomli on Python 3.10)")
    return _parser.loads(text)
