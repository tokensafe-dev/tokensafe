"""
Out-of-the-box syntax guard for OUMV direct workspace edits.

Validates replacement content BEFORE it is persisted so the agent can never
write syntactically broken code through the `oumv/mutate` offline fallback.
Runs strictly on the Python standard library; JavaScript checks shell out to
`node --check` when Node.js is available (best-effort, bounded timeout).

Languages without a checker are reported as "skipped" — honest reporting per
the OUMV spec §8 Mutation Policy (never imply a validation that did not run).
"""

import ast
import os
import re
import warnings
import shutil
import subprocess
import tempfile
from typing import Dict

_NODE_TIMEOUT_SEC = 10.0

_EXT_STRATEGY = {
    ".py": "python-ast",
    ".js": "node-check",
    ".mjs": "node-check",
    ".cjs": "node-check",
    # Tree-sitter covers the languages node/AST cannot: TypeScript/TSX are the
    # ones that cost a real repair loop (2026-12-08 paidz: 23 TS/TSX errors).
    ".ts": "treesitter",
    ".tsx": "treesitter",
    ".jsx": "treesitter",
    ".go": "treesitter",
    ".rs": "treesitter",
    ".java": "treesitter",
    ".cs": "treesitter",
    ".php": "treesitter",
    ".kt": "treesitter",
    ".swift": "treesitter",
    ".rb": "treesitter",
    ".c": "treesitter",
    ".h": "treesitter",
    ".cpp": "treesitter",
    ".cc": "treesitter",
    ".cxx": "treesitter",
    ".hpp": "treesitter",
}


def _first_error_line(node) -> int:
    """1-based line of the first ERROR/missing node, 0 when none."""
    try:
        if node.type == "ERROR" or getattr(node, "is_missing", False):
            return int(node.start_point[0]) + 1
        for child in node.children:
            line = _first_error_line(child)
            if line:
                return line
    except Exception:
        return 0
    return 0


_JSX_RE = re.compile(r"</[A-Za-z>]|/>")
_COMMON_TYPING_NAMES = frozenset({
    "Optional", "List", "Dict", "Tuple", "Set", "FrozenSet",
    "Any", "Callable", "Sequence", "Iterable", "Mapping", "Union",
})


def _check_missing_python_typing_imports(tree: ast.AST) -> str:
    """Detect unmistakable missing typing imports in runtime annotations."""
    body = list(getattr(tree, "body", []) or [])
    for node in body:
        if (
            isinstance(node, ast.ImportFrom)
            and node.module == "__future__"
            and any(a.name == "annotations" for a in node.names)
        ):
            return ""
    defined = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                defined.add((a.asname or a.name).split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            for a in node.names:
                if a.name == "*":
                    return ""
                defined.add(a.asname or a.name)
        elif isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            defined.add(node.name)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            defined.add(node.id)
    missing = set()
    for node in ast.walk(tree):
        ann = None
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            ann = [node.returns] + [a.annotation for a in node.args.args + node.args.posonlyargs + node.args.kwonlyargs]
        elif isinstance(node, ast.AnnAssign):
            ann = [node.annotation]
        if not ann:
            continue
        for expr in ann:
            if expr is None:
                continue
            for sub in ast.walk(expr):
                if isinstance(sub, ast.Name) and sub.id in _COMMON_TYPING_NAMES and sub.id not in defined:
                    missing.add(sub.id)
    if not missing:
        return ""
    return f"possible missing typing import(s): {', '.join(sorted(missing))}"


def _check_treesitter(ext: str, content: str) -> Dict[str, str]:
    try:
        from tokensafe.treesitter_backend import TreeSitterBackend
        parser = TreeSitterBackend.get_parser(ext)
    except Exception:
        parser = None
    if parser is None:
        return {"status": "skipped", "tool": "tree-sitter",
                "error": f"tree-sitter grammar for {ext or 'unknown extension'} unavailable"}
    try:
        tree = parser.parse(content.encode("utf-8", "replace"))
    except Exception as e:  # noqa: BLE001 - guard must never raise
        return {"status": "skipped", "tool": "tree-sitter", "error": str(e)}
    if not getattr(tree.root_node, "has_error", False):
        return {"status": "passed", "tool": "tree-sitter"}
    line = _first_error_line(tree.root_node)
    return {
        "status": "failed",
        "tool": "tree-sitter",
        "error": f"line {line}: syntax error" if line else "syntax error",
    }


def check_syntax(abs_path: str, content: str) -> Dict[str, str]:
    """
    Pre-flight syntax validation for a direct workspace edit.

    Returns {"status": "passed"|"failed"|"skipped", "tool": str, "error": str}.
    Never raises: a language we cannot validate is reported as "skipped".
    """
    ext = os.path.splitext(abs_path)[1].lower()
    strategy = _EXT_STRATEGY.get(ext)

    if strategy == "python-ast":
        try:
            py_src = content[1:] if content.startswith("\ufeff") else content
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", SyntaxWarning)
                tree = ast.parse(py_src)
            # Non-blocking hint for obvious missing typing imports (e.g. Optional
            # used in a runtime annotation without `from __future__ import annotations`).
            _typing_warn = _check_missing_python_typing_imports(tree)
            res = {"status": "passed", "tool": "python-ast"}
            if _typing_warn:
                res["warning"] = _typing_warn
            return res
        except SyntaxError as e:
            return {"status": "failed", "tool": "python-ast", "error": f"line {e.lineno}: {e.msg}"}
        except Exception as e:
            return {"status": "failed", "tool": "python-ast", "error": str(e)}

    if strategy == "node-check":
        node_bin = shutil.which("node")
        if not node_bin:
            return {"status": "skipped", "tool": "node-check", "error": "node not found on PATH"}
        # `node --check` requires a file: validate a temp copy so the target stays untouched.
        tmp_fd, tmp_path = tempfile.mkstemp(suffix=ext, prefix="tokensafe_syntax_")
        try:
            with os.fdopen(tmp_fd, "w", encoding="utf-8") as f:
                f.write(content)
            # Reachable from write handlers (apply_edits, oumv mutate): cancellable
            # with the tools/call, and a timeout stops the whole process group.
            from tokensafe.proc_run import run_cancellable
            proc = run_cancellable(
                [node_bin, "--check", tmp_path],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=_NODE_TIMEOUT_SEC,
            )
            if proc.status != "exited":
                return {"status": "skipped", "tool": "node-check", "error": proc.status}
            if proc.returncode == 0:
                return {"status": "passed", "tool": "node --check"}
            if _JSX_RE.search(content):
                # node cannot parse JSX, which many projects keep in plain .js files.
                return _check_treesitter(".jsx", content)
            output = (proc.stderr or proc.stdout or "").strip()
            # The first line names the temp copy, not the problem.
            where = re.search(re.escape(os.path.basename(tmp_path)) + r":(\d+)", output)
            reason = re.search(r"^\w*Error: .*$", output, re.MULTILINE)
            return {
                "status": "failed",
                "tool": "node --check",
                "error": (f"line {where.group(1)}: " if where else "")
                + (reason.group(0) if reason else "syntax check failed"),
            }
        except subprocess.TimeoutExpired:
            return {"status": "skipped", "tool": "node-check", "error": "timeout"}
        except Exception as e:  # noqa: BLE001 - guard must never raise
            return {"status": "skipped", "tool": "node-check", "error": str(e)}
        finally:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass

    if strategy == "treesitter":
        return _check_treesitter(ext, content)

    return {
        "status": "skipped",
        "tool": "none",
        "error": f"no syntax checker for {ext or 'unknown extension'}",
    }
