"""Detect a workspace TokenSafe checkout that is newer than the serving engine.

The host keeps the MCP server process it launched when the session started. A
fix that lands in a checkout of this repo (or in a fresh `tokensafe update`)
stays invisible to every tool call until the host restarts, so the same error
class repeats while the footer keeps printing a plausible version. Comparing
the serving version with the version of the checkout the agent is working in
surfaces that in one line instead of guesswork.
"""

import json
import os
import re
import shlex
from typing import Optional, Tuple

_NUM_RE = re.compile(r"(\d+)(?:\.(\d+))?(?:\.(\d+))?")


def parse_version(value) -> Optional[tuple]:
    """(major, minor, patch) of a version string, or None when unparsable."""
    match = _NUM_RE.search(str(value or ""))
    if not match:
        return None
    return tuple(int(part or 0) for part in match.groups())


def _package_version(path: str) -> str:
    """Version of a package.json that belongs to TokenSafe, else ""."""
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except Exception:
        return ""
    if not isinstance(data, dict):
        return ""
    name = str(data.get("name") or "")
    if name and "tokensafe" not in name.lower():
        return ""
    return str(data.get("version") or "")


def checkout_info(root: str) -> Tuple[str, str]:
    """(version, checkout_dir) of the TokenSafe checkout under `root`, or ("", "")."""
    if not root:
        return "", ""
    for candidate in (
        os.path.join(root, "package.json"),
        os.path.join(root, "tokensafe", "package.json"),
    ):
        if os.path.isfile(candidate):
            version = _package_version(candidate)
            if version:
                return version, os.path.dirname(candidate)
    return "", ""


def checkout_version(root: str) -> str:
    """Version of the TokenSafe checkout directly under `root`, or ""."""
    return checkout_info(root)[0]


def notice(serving_version: str, root: str) -> Optional[str]:
    """One-line warning when the workspace checkout is ahead of the serving engine."""
    serving = parse_version(serving_version)
    if not serving or not root:
        return None
    checkout, checkout_dir = checkout_info(root)
    local = parse_version(checkout)
    if not local or local <= serving:
        return None
    quoted_dir = (
        f'"{checkout_dir}"' if (" " in checkout_dir and os.name == "nt")
        else (shlex.quote(checkout_dir) if os.name != "nt" else checkout_dir)
    )
    return (
        f"the serving TokenSafe engine is v{serving_version}, but this workspace holds a "
        f"v{checkout} checkout; the checkout's fixes are not active until the host restarts "
        f"with it installed (`cd {quoted_dir} && npm i -g .`, then restart the host)"
    )
