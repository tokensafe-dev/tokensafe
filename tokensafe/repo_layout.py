"""Shared repository traversal defaults and cache schema constants."""

from __future__ import annotations

DEFAULT_IGNORED_DIRS = frozenset({
    ".git", ".hg", ".svn", "node_modules", "vendor", ".venv", "venv", "__pycache__", "dist", "build",
    ".next", ".turbo", ".idea", ".vscode", "coverage", ".pytest_cache",
    ".mypy_cache", ".gemini", ".system_generated", "data", "tokensafe.egg-info",
    "Library", "Applications", "Pictures", "Movies", "Music", "Downloads",
    ".cache", ".npm", ".bun", ".rustup", ".cargo", ".local", ".output", ".vite",
    "target", "tokensafe-out", ".worktrees",
})

IGNORED_EXTS = frozenset({
    ".pyc", ".pyo", ".pyd", ".so", ".dll", ".dylib", ".exe", ".bin",
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".svg",
    ".woff", ".woff2", ".ttf", ".eot", ".mp4", ".mp3", ".wav",
    ".zip", ".tar", ".gz", ".tgz", ".whl", ".jar", ".db", ".sqlite",
    ".sqlite3", ".wasm",
})

CODE_EXTS = frozenset({
    ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs",
    ".py", ".pyw", ".go", ".rs", ".java", ".cpp", ".cc", ".c", ".h", ".hpp",
    ".php", ".rb", ".vue", ".svelte", ".swift", ".kt", ".kts", ".cs", ".gd",
    ".json", ".toml", ".yaml", ".yml", ".md", ".sql", ".sh", ".bash",
})

DEFAULT_FIXTURE_DIRS = frozenset({
    "testdata", "testData", "__fixtures__", "__snapshots__", "__mocks__",
    "testfixtures", "testFixtures",
})

# v8: JS/TS dynamic imports & import.meta.glob; v9: Python submodule imports & decorator ranges;
# v10: content_hash + scip_doc_hash on file_stats, provenance on edges.
CACHE_SCHEMA_VERSION = 11


def load_graph_excludes(root: str):
    """Load optional ``.tokensafe/graph.json`` exclude rules for ``root``.

    Returns ``(excluded_dir_names_lower, exclude_globs, include_fixtures)``.
    Fast no-op when the config file does not exist.
    """
    import json
    import os

    cfg_path = os.path.join(os.path.abspath(root), ".tokensafe", "graph.json")
    if not os.path.isfile(cfg_path):
        return set(), [], False
    try:
        with open(cfg_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return set(), [], False
    except (OSError, ValueError):
        return set(), [], False
    include_fixtures = bool(data.get("include_fixtures", False))
    raw_excludes = data.get("exclude") or []
    dir_names = set()
    globs = []
    if isinstance(raw_excludes, list):
        for pat in raw_excludes:
            s = str(pat or "").strip().replace("\\", "/")
            if not s:
                continue
            globs.append(s)
            stripped = s.rstrip("/")
            if stripped.startswith("**/") and "/" not in stripped[3:]:
                dir_names.add(stripped[3:].lower())
    return dir_names, globs, include_fixtures
