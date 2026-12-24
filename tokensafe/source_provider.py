"""Freshness-aware source resolver with explicit ``ranges_trustworthy`` flag.

Every reader that slices a file by indexed line ranges should resolve the body
through ``HybridSourceProvider`` so drifted local files never get silently
sliced with stale ``[line_start, line_end]`` bounds.
"""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from typing import Dict, Optional


@dataclass(frozen=True)
class ResolvedSource:
    """Result of resolving one file body against its indexed content hash."""

    text: Optional[str]
    freshness: str  # "fresh" | "drifted" | "as-built" | "missing"
    from_disk: bool
    ranges_trustworthy: bool
    content_hash: str = ""
    banner: str = ""


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


class HybridSourceProvider:
    """Resolves file text from disk (preferred) or optional remote as-built store.

    - Disk present & hash matches index (or index has no hash yet): ``fresh``,
      ``ranges_trustworthy=True``.
    - Disk present & hash differs from index: ``drifted``,
      ``ranges_trustworthy=False``, banner set so callers refresh before slicing.
    - Disk absent & remote body present: ``as-built``, ``ranges_trustworthy=True``.
    - Neither present: ``missing``, ``ranges_trustworthy=False``.
    """

    def __init__(self, root_dir: Optional[str] = None, remote_bodies: Optional[Dict[str, str]] = None):
        self.root_dir = os.path.abspath(root_dir) if root_dir else None
        self.remote_bodies = remote_bodies or {}
        self._cache: Dict[str, ResolvedSource] = {}

    def resolve(
        self,
        rel_path: str,
        indexed_hash: str = "",
        *,
        abs_path: Optional[str] = None,
        remote_body: Optional[str] = None,
    ) -> ResolvedSource:
        norm_rel = rel_path.replace("\\", "/")
        cache_key = f"{norm_rel}|{indexed_hash}|{abs_path or ''}"
        cached = self._cache.get(cache_key)
        if cached is not None:
            return cached

        full_path = abs_path
        if not full_path and self.root_dir:
            full_path = os.path.join(self.root_dir, norm_rel)

        result: ResolvedSource
        if full_path and os.path.isfile(full_path):
            try:
                with open(full_path, "rb") as f:
                    raw = f.read()
                disk_hash = sha256_bytes(raw)
                text = raw.decode("utf-8", errors="replace")
            except OSError:
                text = None
                disk_hash = ""
            if text is not None:
                if not indexed_hash or disk_hash == indexed_hash:
                    result = ResolvedSource(
                        text=text,
                        freshness="fresh",
                        from_disk=True,
                        ranges_trustworthy=True,
                        content_hash=disk_hash,
                    )
                else:
                    result = ResolvedSource(
                        text=text,
                        freshness="drifted",
                        from_disk=True,
                        ranges_trustworthy=False,
                        content_hash=disk_hash,
                        banner=(
                            f"⚠ {norm_rel} changed on disk since last index sync "
                            "— refreshed live AST ranges."
                        ),
                    )
            else:
                result = ResolvedSource(
                    text=None,
                    freshness="missing",
                    from_disk=False,
                    ranges_trustworthy=False,
                )
        else:
            body = remote_body if remote_body is not None else self.remote_bodies.get(norm_rel)
            if body is not None:
                result = ResolvedSource(
                    text=body,
                    freshness="as-built",
                    from_disk=False,
                    ranges_trustworthy=True,
                    content_hash=sha256_text(body),
                    banner=f"ℹ {norm_rel} served from as-built snapshot (no local checkout).",
                )
            else:
                result = ResolvedSource(
                    text=None,
                    freshness="missing",
                    from_disk=False,
                    ranges_trustworthy=False,
                )

        self._cache[cache_key] = result
        return result
