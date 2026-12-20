"""Oracle & test firewall for isolated agent evaluation and auto-fixes.

Keeps hidden acceptance tests, task/oracle files, study directories, and
policy configs out of reach of the authoring/solving agent, even across
symlink traversal or tool-argument path tricks.
"""

from __future__ import annotations

import fnmatch
import os
from typing import Any, Callable, Dict, Optional, Sequence, Tuple
_REVIEW_PROTECTED_PATTERNS = (
    ".tokensafe/review.json",
    ".github/workflows/*",
    ".gitlab-ci.yml",
    ".github/codeowners",
    "codeowners",
    "docs/codeowners",
    "pytest.ini",
    "tox.ini",
    "setup.cfg",
    "conftest.py",
    "jest.config.*",
    "vitest.config.*",
    "playwright.config.*",
    "cypress.config.*",
    "karma.conf.*",
)


class FirewallViolation(PermissionError):
    """Raised when an agent tool call attempts to access a protected or escaped path."""

    def __init__(self, reason: str, path: str = ""):
        super().__init__(reason)
        self.reason = reason
        self.path = path


def _real(path: str) -> str:
    return os.path.realpath(os.path.abspath(os.path.expanduser(path)))


def _is_within(candidate: str, parent: str) -> bool:
    cand = _real(candidate)
    root = _real(parent)
    return cand == root or cand.startswith(root + os.sep)


def is_protected_review_path(rel_path: str) -> bool:
    """True when `rel_path` is a policy/CI/test file that auto-fixers must never rewrite."""
    norm = str(rel_path or "").replace("\\", "/").strip()
    while norm.startswith("./"):
        norm = norm[2:]
    norm = norm.lstrip("/").lower()
    if not norm:
        return False
    parts = norm.split("/")
    base = parts[-1]
    for pat in _REVIEW_PROTECTED_PATTERNS:
        if "/" in pat:
            if fnmatch.fnmatch(norm, pat):
                return True
        elif fnmatch.fnmatch(base, pat):
            return True
    if any(p in ("tests", "__tests__", "test", "spec") for p in parts[:-1]):
        return True
    if (
        base.startswith("test_")
        or base.endswith(("_test.py", "_test.go", ".test.js", ".test.ts", ".test.tsx", ".spec.js", ".spec.ts", ".spec.tsx"))
    ):
        return True
    return False


class FirewallPolicy:
    """Path-jail and hidden-oracle policy enforced around agent tool calls."""

    def __init__(
        self,
        workspace_root: str,
        *,
        denied_paths: Sequence[str] = (),
        read_only_paths: Sequence[str] = (),
        denied_globs: Sequence[str] = (),
        allow_outside_read: bool = False,
    ):
        self.workspace_root = _real(workspace_root)
        self.denied_paths: Tuple[str, ...] = tuple(_real(p) for p in denied_paths if p)
        self.read_only_paths: Tuple[str, ...] = tuple(_real(p) for p in read_only_paths if p)
        self.denied_globs: Tuple[str, ...] = tuple(str(g) for g in denied_globs if g)
        self.allow_outside_read = bool(allow_outside_read)

    def _resolve(self, raw_path: str) -> str:
        text = str(raw_path or "").strip()
        if not text:
            return self.workspace_root
        candidate = text if os.path.isabs(text) else os.path.join(self.workspace_root, text)
        return _real(candidate)

    def _matches_denied_glob(self, resolved: str) -> bool:
        if not self.denied_globs:
            return False
        if _is_within(resolved, self.workspace_root):
            rel = os.path.relpath(resolved, self.workspace_root).replace(os.sep, "/")
        else:
            rel = resolved.replace(os.sep, "/")
        for pat in self.denied_globs:
            if fnmatch.fnmatch(rel, pat) or fnmatch.fnmatch(os.path.basename(rel), pat):
                return True
        return False

    def is_denied(self, raw_path: str) -> bool:
        if not raw_path:
            return False
        resolved = self._resolve(raw_path)
        for denied in self.denied_paths:
            if _is_within(resolved, denied):
                return True
        if self._matches_denied_glob(resolved):
            return True
        return False

    def assert_readable(self, raw_path: str) -> str:
        resolved = self._resolve(raw_path)
        if not self.allow_outside_read and not _is_within(resolved, self.workspace_root):
            raise FirewallViolation(
                f"firewall blocked read outside workspace: {raw_path}", path=raw_path
            )
        if self.is_denied(resolved):
            raise FirewallViolation(
                f"firewall blocked access to protected oracle/private path: {raw_path}",
                path=raw_path,
            )
        return resolved

    def assert_writable(self, raw_path: str) -> str:
        resolved = self._resolve(raw_path)
        if not _is_within(resolved, self.workspace_root):
            raise FirewallViolation(
                f"firewall blocked write outside workspace: {raw_path}", path=raw_path
            )
        if self.is_denied(resolved):
            raise FirewallViolation(
                f"firewall blocked write to protected oracle/private path: {raw_path}",
                path=raw_path,
            )
        for ro in self.read_only_paths:
            if _is_within(resolved, ro):
                raise FirewallViolation(
                    f"firewall blocked write to read-only path: {raw_path}", path=raw_path
                )
        return resolved

    def guard_mcp_call(self, tool_name: str, args: Dict[str, Any]) -> Optional[str]:
        """Inspect TokenSafe MCP tool arguments; returns an error string if blocked."""
        try:
            for key in ("path", "file_path", "scope", "root", "cwd"):
                val = args.get(key)
                if isinstance(val, str) and val.strip():
                    if key in ("root", "cwd"):
                        if not _is_within(val, self.workspace_root):
                            return f"firewall blocked {tool_name}: {key} outside workspace ({val})"
                    elif tool_name in ("apply_edits", "edit_file", "delete_range", "move_range", "rename_symbol"):
                        self.assert_writable(val)
                    else:
                        self.assert_readable(val)

            for list_key in ("paths", "queries"):
                items = args.get(list_key)
                if isinstance(items, list) and list_key == "paths":
                    for item in items:
                        if isinstance(item, str) and item.strip():
                            self.assert_readable(item)

            targets = args.get("targets")
            if isinstance(targets, list):
                for item in targets:
                    if isinstance(item, dict) and isinstance(item.get("path"), str):
                        self.assert_readable(item["path"])

            edits = args.get("edits")
            if isinstance(edits, list):
                for item in edits:
                    if isinstance(item, dict) and isinstance(item.get("path"), str):
                        self.assert_writable(item["path"])
        except FirewallViolation as exc:
            return exc.reason
        return None


def wrap_tool_with_firewall(
    tool_name: str,
    fn: Callable[..., Any],
    policy: FirewallPolicy,
) -> Callable[..., Any]:
    """Wrap a tool callable so violations return a structured refusal instead of leaking."""

    def guarded(**kwargs: Any) -> Any:
        err = policy.guard_mcp_call(tool_name, kwargs)
        if err:
            return f"firewall: {err}"
        return fn(**kwargs)

    return guarded
