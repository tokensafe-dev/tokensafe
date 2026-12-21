"""Deterministic OUMV routing classifier shared by TokenSafe MCP tools & gateway.

Decides — in code rather than asking the LLM — whether a file or edit should:

* ``skip``          — non-code / style / docs / config / i18n / asset / generated.
                      Pure TokenSafe; zero OUMV delegation, nudge, or auto-live.
* ``static``        — supported code where live verification is unnecessary
                      (e.g. style-only JSX tweaks, test files, comment edits).
                      Served by static ``brief`` / ``impact`` when warm.
* ``live_eligible`` — behavioral code (routes, handlers, controllers, services,
                      components, hooks, state) eligible for ``ensure_live_runtime``
                      and live ``oumv/verify`` under ``apply_edits(verify='auto')``.
"""

from __future__ import annotations
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

import json
import os
import re
from typing import Any, Dict, List, Optional, Sequence

SKIP_EXTS = frozenset({
    ".css", ".scss", ".sass", ".less", ".styl", ".pcss",
    ".md", ".mdx", ".txt", ".rst", ".adoc",
    ".json", ".jsonc", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf",
    ".lock", ".sum",
    ".svg", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".bmp",
    ".woff", ".woff2", ".ttf", ".otf", ".eot",
    ".pdf", ".wasm", ".map", ".csv", ".tsv", ".xml",
})

SKIP_BASENAMES = frozenset({
    "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "bun.lock", "bun.lockb",
    "cargo.lock", "poetry.lock", "uv.lock", "go.sum", "composer.lock",
    "gemfile.lock", "tsconfig.json", "jsconfig.json", ".eslintrc", ".prettierrc",
})

SKIP_DIR_SEGMENTS = frozenset({
    "node_modules", "dist", "build", ".next", ".nuxt", "out", "coverage",
    "__pycache__", ".git", ".tokensafe", ".venv", "venv", "vendor", "target",
    "messages", "locales", "i18n", "fixtures", "__fixtures__",
})

_TEST_FILE_RE = re.compile(
    r"(?:^|/)(?:__tests__|tests|test|spec|specs|e2e)/|"
    r"(?:\.(?:test|spec)\.[A-Za-z0-9]+$)|"
    r"(?:^|/)test_[^/]+\.py$|"
    r"(?:_test\.(?:py|go)$)",
    re.IGNORECASE,
)

_FRONTEND_EXTS = frozenset({".tsx", ".jsx", ".vue", ".html", ".svelte"})
_BACKEND_EXTS = frozenset({".go", ".py", ".java", ".php", ".cs"})
_SHARED_CODE_EXTS = frozenset({".ts", ".js", ".mjs", ".cjs"})

_COMMENT_LINE_RE = re.compile(r"^\s*(?://.*|/\*.*\*/|\*.*|<!--.*-->|#.*)?$")
_STYLE_ATTR_LINE_RE = re.compile(
    r"^\s*(?:"
    r"(?:className|class)\s*=\s*(?:\"(?:[^\"\\]|\\.)*\"|'(?:[^'\\]|\\.)*'|\{\s*`[^`]*`\s*\})\s*,?\s*|"
    r"style\s*=\s*\{\{[^}]*\}\}\s*,?\s*|"
    r"--[a-zA-Z0-9_-]+\s*:\s*[^;]+;?\s*|"
    r"(?:color|background|backgroundColor|border|borderRadius|margin|padding|gap|width|height|"
    r"minWidth|maxWidth|minHeight|maxHeight|fontSize|fontWeight|lineHeight|letterSpacing|"
    r"textAlign|display|flex|flexDirection|alignItems|justifyContent|grid|opacity|zIndex|"
    r"boxShadow|transition|transform|position|top|right|bottom|left|overflow|cursor)"
    r"\s*:\s*['\"`][^'\"`]*['\"`]\s*,?\s*"
    r")$"
)

_VALID_AUTO_LIVE = frozenset({"auto", "attach", "off"})


def auto_live_mode(workspace_dir: Optional[str] = None) -> str:
    """Resolve ``auto | attach | off`` policy. Defaults to ``auto``."""
    env_raw = (os.environ.get("TOKENSAFE_OUMV_AUTO_LIVE") or "").strip().lower()
    if env_raw in _VALID_AUTO_LIVE:
        return env_raw
    if env_raw in ("0", "false", "no", "disabled"):
        return "off"
    if workspace_dir:
        cfg_path = os.path.join(workspace_dir, ".tokensafe", "oumv.json")
        if os.path.isfile(cfg_path):
            try:
                with open(cfg_path, "r", encoding="utf-8") as fh:
                    data = json.load(fh)
                if isinstance(data, dict):
                    raw = data.get("autoLive")
                    if raw is None and isinstance(data.get("runtime"), dict):
                        raw = data["runtime"].get("autoLive")
                    val = str(raw or "").strip().lower()
                    if val in _VALID_AUTO_LIVE:
                        return val
            except Exception as _ts_exc:
                _ts_record_swallowed('oumv_router', _ts_exc)
    return "auto"


def resolve_repo_root(file_path: str, fallback_ws: str = "") -> str:
    """Return the enclosing repository root for ``file_path``.

    In a container workspace of multiple repos (e.g. ``tokensafe-app/`` holding
    ``tokensafe-site/`` and ``tokensafe-backend/``), the session workspace root
    has no manifest of its own; resolving via ``GraphEngine.find_project_root``
    ensures OUMV classifies the file against the repo that actually owns it.
    """
    candidate = ""
    if file_path:
        try:
            abs_path = os.path.abspath(
                file_path if os.path.isabs(file_path) else os.path.join(fallback_ws or os.getcwd(), file_path)
            )
            from tokensafe.graph_engine import GraphEngine
            found = GraphEngine.find_project_root(abs_path)
            if found and os.path.isdir(found):
                candidate = found
        except Exception:
            candidate = ""
    if candidate:
        return os.path.realpath(candidate)
    if fallback_ws and os.path.isdir(fallback_ws):
        return os.path.realpath(os.path.abspath(fallback_ws))
    return ""


def _is_skipped_path(rel_path: str, abs_path: str) -> Optional[str]:
    norm = rel_path.replace("\\", "/").lstrip("./")
    base = os.path.basename(abs_path).lower()
    if base in SKIP_BASENAMES or base.startswith(".env"):
        return "config"
    if base.endswith(".d.ts") or base.endswith(".min.js") or base.endswith(".min.css"):
        return "generated"
    ext = os.path.splitext(base)[1].lower()
    if ext in SKIP_EXTS:
        if ext in (".css", ".scss", ".sass", ".less", ".styl", ".pcss"):
            return "style"
        if ext in (".md", ".mdx", ".txt", ".rst", ".adoc"):
            return "docs"
        if ext in (".json", ".jsonc", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf", ".xml"):
            return "config"
        return "asset"
    parts = [p.lower() for p in norm.split("/") if p]
    for seg in parts[:-1]:
        if seg in SKIP_DIR_SEGMENTS:
            if seg in ("messages", "locales", "i18n"):
                return "i18n"
            return "generated"
    return None


def is_test_file(rel_path: str) -> bool:
    norm = str(rel_path or "").replace("\\", "/").lstrip("./")
    return bool(_TEST_FILE_RE.search(norm))


def _hunk_lines(value: Any) -> List[str]:
    if isinstance(value, list):
        return [str(v) for v in value]
    if isinstance(value, str):
        return value.splitlines()
    return []


def _is_comment_or_style_only_hunks(hunks: Sequence[Dict[str, Any]], ext: str) -> Optional[str]:
    """Return 'comment-only' or 'style-only' if every changed line is inert."""
    changed_lines: List[str] = []
    for h in hunks:
        if not isinstance(h, dict):
            continue
        changed_lines.extend(_hunk_lines(h.get("target")))
        changed_lines.extend(_hunk_lines(h.get("replacement")))
    non_empty = [ln for ln in changed_lines if ln.strip()]
    if not non_empty:
        return None
    if all(_COMMENT_LINE_RE.match(ln) for ln in non_empty):
        return "comment-only"
    if ext in _FRONTEND_EXTS:
        if all(_COMMENT_LINE_RE.match(ln) or _STYLE_ATTR_LINE_RE.match(ln) for ln in non_empty):
            return "style-only"
    return None


def classify_file(workspace: str, file_path: str, use_cache: bool = True) -> Dict[str, Any]:
    """Classify a single file into ``skip``, ``static``, or ``live_eligible``."""
    if not file_path:
        return {"route": "skip", "repo_root": "", "pkg": None, "rel_path": "", "reason": "empty-path"}
    abs_path = os.path.abspath(
        file_path if os.path.isabs(file_path) else os.path.join(workspace or os.getcwd(), file_path)
    )
    repo_root = resolve_repo_root(abs_path, workspace)
    if not repo_root:
        return {"route": "skip", "repo_root": "", "pkg": None, "rel_path": "", "reason": "no-repo-root"}
    try:
        rel_path = os.path.relpath(os.path.realpath(abs_path), repo_root).replace(os.sep, "/")
    except ValueError:
        rel_path = os.path.basename(abs_path)

    skip_reason = _is_skipped_path(rel_path, abs_path)
    if skip_reason:
        return {
            "route": "skip",
            "repo_root": repo_root,
            "pkg": None,
            "rel_path": rel_path,
            "reason": skip_reason,
        }

    pkg = None
    try:
        from tokensafe.retrofit import is_path_in_supported_oumv_scope
        pkg = is_path_in_supported_oumv_scope(repo_root, abs_path, use_cache=use_cache)
    except Exception:
        pkg = None

    if not pkg:
        return {
            "route": "skip",
            "repo_root": repo_root,
            "pkg": None,
            "rel_path": rel_path,
            "reason": "unsupported-stack",
        }

    if is_test_file(rel_path):
        return {
            "route": "static",
            "repo_root": repo_root,
            "pkg": pkg,
            "rel_path": rel_path,
            "reason": "test-file",
        }

    ext = os.path.splitext(abs_path)[1].lower()
    if ext in _BACKEND_EXTS or ext in _FRONTEND_EXTS or ext in _SHARED_CODE_EXTS:
        return {
            "route": "live_eligible",
            "repo_root": repo_root,
            "pkg": pkg,
            "rel_path": rel_path,
            "reason": f"{pkg.get('role') or 'app'}:{pkg.get('framework') or pkg.get('provider') or 'code'}",
        }

    return {
        "route": "static",
        "repo_root": repo_root,
        "pkg": pkg,
        "rel_path": rel_path,
        "reason": "non-behavioral-ext",
    }


def classify_edit(
    workspace: str,
    file_path: str,
    hunks: Optional[Sequence[Dict[str, Any]]] = None,
    use_cache: bool = True,
) -> Dict[str, Any]:
    """Classify an edit, downgrading comment-only or style-only JSX hunks."""
    verdict = classify_file(workspace, file_path, use_cache=use_cache)
    if verdict["route"] != "live_eligible" or not hunks:
        return verdict
    ext = os.path.splitext(file_path)[1].lower()
    downgrade = _is_comment_or_style_only_hunks(hunks, ext)
    if downgrade:
        verdict = dict(verdict, route="static", reason=downgrade)
    return verdict


def is_behavioral_file(
    workspace: str,
    file_path: str,
    hunks: Optional[Sequence[Dict[str, Any]]] = None,
    use_cache: bool = True,
) -> bool:
    return classify_edit(workspace, file_path, hunks=hunks, use_cache=use_cache)["route"] == "live_eligible"
