"""Shared repository traversal defaults and cache schema constants."""

from __future__ import annotations


def split_lines(text: str) -> list[str]:
    """Physical lines of ``text`` as every reader numbers them: one per ``\\n``.

    ``str.splitlines()`` also breaks on form feeds, NEL and U+2028, so a list
    built with it drifts from ``ast``/tree-sitter rows, ``open()`` iteration,
    ripgrep and the editor after the first such character, and slices taken
    from it return the wrong lines.
    """
    if not text:
        return []
    lines = text.split("\n")
    if lines[-1] == "":
        lines.pop()
    return [ln[:-1] if ln.endswith("\r") else ln for ln in lines] if "\r" in text else lines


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
# v10: content_hash + scip_doc_hash on file_stats, provenance on edges;
# v12: lines counted on "\n" only (form feed, U+2028), BOM files parse.
CACHE_SCHEMA_VERSION = 12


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


REPO_MARKER_NAMES = (
    "package.json", "pyproject.toml", "go.mod", "Cargo.toml", "pom.xml",
    "build.gradle", "composer.json", "Gemfile", "mix.exs", "CMakeLists.txt",
)


def _dir_has_repo_marker(entries: set[str] | list[str]) -> bool:
    """Return True when a directory listing contains ``.git`` or a known repo marker."""
    return ".git" in entries or any(name in entries for name in REPO_MARKER_NAMES)


def multi_repo_children(path: str, limit: int = 40) -> list[str]:
    """Child directories that are repositories themselves, when ``path`` is not.

    ``path`` counts as a project when it carries a marker or a ``.git`` of its own;
    a folder of repositories carries neither and is reported instead of being
    crawled as one giant graph.
    """
    import os

    try:
        entries = sorted(os.listdir(path))
    except OSError:
        return []
    if _dir_has_repo_marker(entries):
        return []
    children: list[str] = []
    for name in entries:
        if name.startswith("."):
            continue
        child = os.path.join(path, name)
        if not os.path.isdir(child):
            continue
        try:
            child_entries = set(os.listdir(child))
        except OSError:
            continue
        if _dir_has_repo_marker(child_entries):
            children.append(name)
            if len(children) >= limit:
                break
    return children
