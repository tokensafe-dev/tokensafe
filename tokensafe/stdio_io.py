"""UTF-8 stdio for hosts whose console defaults to a legacy code page.

On Windows a pipe is decoded with the ANSI code page (cp1252) unless
``PYTHONUTF8``/``PYTHONIOENCODING`` is set. A single CJK character or emoji in a
file then raised ``UnicodeEncodeError`` inside the MCP server's write, which the
loop caught by exiting — every later tool call failed. Hooks had the same
problem on input and silently fell back to ``{}``.

``ensure_utf8_stdio`` fixes the streams a process already owns;
``read_stdin_text`` reads the hook payload from the raw buffer so decoding never
depends on the console at all.
"""

from __future__ import annotations
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

import json
import sys
from typing import Any, Dict


def ensure_utf8_stdio() -> None:
    """Reconfigure standard streams to UTF-8 with replacement error handling."""
    for name in ("stdin", "stdout", "stderr"):
        stream = getattr(sys, name, None)
        if stream is None:
            continue
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception as _ts_exc:
            _ts_record_swallowed('stdio_io', _ts_exc)


def read_stdin_text() -> str:
    """Read raw stdin bytes decoded strictly as UTF-8."""
    try:
        buffer = getattr(sys.stdin, "buffer", None)
        if buffer is not None:
            return buffer.read().decode("utf-8", "replace")
        return sys.stdin.read()
    except Exception:
        return ""


def read_payload() -> Dict[str, Any]:
    """Parse a JSON object payload from UTF-8 stdin, returning {} on error."""
    raw = read_stdin_text()
    if not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}
