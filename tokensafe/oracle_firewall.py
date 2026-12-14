"""Oracle & test firewall for isolated agent evaluation and auto-fixes.

Keeps hidden acceptance tests, task/oracle files, study directories, and
policy configs out of reach of the authoring/solving agent, even across
symlink traversal or tool-argument path tricks.
"""

from __future__ import annotations

import fnmatch
import os
import shutil
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

_DEFAULT_IGNORED_COPY_DIRS = frozenset({".git", "__pycache__", "node_modules", ".venv", ".mypy_cache"})
_REVIEW_PROTECTED_PATTERNS = (
    ".tokensafe/review.json",
    ".github/workflows/*",
    ".gitlab-ci.yml",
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
    norm = str(rel_path or "").replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    if not norm:
        return False
    for pat in _REVIEW_PROTECTED_PATTERNS:
        if fnmatch.fnmatch(norm, pat):
            return True
    parts = norm.split("/")
    if any(p in ("tests", "__tests__", "test", "spec") for p in parts[:-1]):
        return True
    base = parts[-1].lower()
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

    def filter_paths(self, paths: Iterable[str]) -> List[str]:
        return [p for p in paths if not self.is_denied(p)]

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


def prepare_isolated_workspace(
    source_repo: str,
    dest_dir: str,
    *,
    exclude_globs: Sequence[str] = (),
    strip_git: bool = True,
) -> str:
    """Create a clean authoring workspace without git history or hidden oracle files."""
    src = _real(source_repo)
    dst = os.path.abspath(dest_dir)
    if os.path.exists(dst):
        shutil.rmtree(dst)
    os.makedirs(dst, exist_ok=True)

    for root, dirs, files in os.walk(src):
        rel_root = os.path.relpath(root, src)
        rel_prefix = "" if rel_root == "." else rel_root.replace(os.sep, "/")

        kept_dirs: List[str] = []
        for d in sorted(dirs):
            if strip_git and d == ".git":
                continue
            if d in _DEFAULT_IGNORED_COPY_DIRS:
                continue
            rel_d = f"{rel_prefix}/{d}" if rel_prefix else d
            if any(fnmatch.fnmatch(rel_d, pat) or fnmatch.fnmatch(d, pat) for pat in exclude_globs):
                continue
            kept_dirs.append(d)
        dirs[:] = kept_dirs

        target_dir = dst if rel_root == "." else os.path.join(dst, rel_root)
        os.makedirs(target_dir, exist_ok=True)
        for name in sorted(files):
            rel_f = f"{rel_prefix}/{name}" if rel_prefix else name
            if any(fnmatch.fnmatch(rel_f, pat) or fnmatch.fnmatch(name, pat) for pat in exclude_globs):
                continue
            src_file = os.path.join(root, name)
            if os.path.islink(src_file):
                # Do not copy symlinks that could point outside the isolated copy.
                continue
            shutil.copy2(src_file, os.path.join(target_dir, name))
    return dst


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
