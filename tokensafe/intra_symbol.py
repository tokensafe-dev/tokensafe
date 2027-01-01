"""Intra-Symbol Progressive Folding (L0 -> L1 -> L2) for giant classes/structs/impls.

When a caller requests `symbol="BigClass"` spanning > `line_threshold` (120) lines
without specifying a method (`BigClass.method`) or `force_full=True`, emits an
L1 Class Outline: declaration, fields/attributes, and every method signature
with exact `[Lstart-Lend]` spans plus a reversible `#hash` stash of the full body.
Pure Python stdlib (Python AST exact + brace-aware outline for TS/JS/Go/Rust/Java/C#/PHP/Swift/C/C++).
Kill switch: `TOKENSAFE_INTRA_SYMBOL_FOLD=0`.
"""
from __future__ import annotations

import ast
import warnings
import os
import re
from typing import List, Optional, Set, Tuple

from tokensafe.repo_layout import split_lines
from tokensafe.stash import stash_block
from tokensafe.tokenizer import count_tokens

_DEFAULT_THRESHOLD = 120
_CLASS_DEF_RE = re.compile(
    r"^\s*(?:export\s+)?(?:default\s+)?(?:public\s+|private\s+|protected\s+|internal\s+|open\s+|final\s+|abstract\s+)*"
    r"(?:(?:class|struct|interface|enum|extension|protocol|impl(?:\s*<[^>]+>)?)\s+([A-Za-z_]\w*)|type\s+([A-Za-z_]\w*)\s+(?:struct|interface)\b)"
)
_STR_COMMENT_RE = re.compile(r'//.*$|/\*.*?\*/|"(?:\\.|[^"\\])*"|\x27(?:\\.|[^\x27\\])*\x27|`(?:\\.|[^`\\])*`')


def _brace_delta(line: str) -> Tuple[int, int]:
    cleaned = _STR_COMMENT_RE.sub("", line)
    return cleaned.count("{"), cleaned.count("}")
_METHOD_SIG_RE = re.compile(
    r"^\s*(?:(?:public|private|protected|internal|open|override|static|async|virtual|abstract|mutating|func|fn|def|function|constructor|init|get|set)\s+)*"
    r"([A-Za-z_]\w*)\s*(?:<[^>]*>)?\s*\([^;{]*(?:\{.*)?$"
)


def intra_symbol_fold_enabled() -> bool:
    return os.environ.get("TOKENSAFE_INTRA_SYMBOL_FOLD", "1").strip().lower() not in ("0", "false", "no", "off")


def outline_python_class(
    code: str,
    class_name: str,
    *,
    line_threshold: int = _DEFAULT_THRESHOLD,
    focus_methods: Optional[Set[str]] = None,
) -> Optional[Tuple[str, int, int]]:
    """Return `(outline_text, orig_tokens, new_tokens)` if class > threshold, else None."""
    if not intra_symbol_fold_enabled() or not code or "." in class_name:
        return None
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            tree = ast.parse(code.lstrip("\ufeff"))
    except SyntaxError:
        return None
    target: Optional[ast.ClassDef] = None
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == class_name:
            target = node
            break
    if target is None:
        return None
    end_ln = getattr(target, "end_lineno", target.lineno)
    span = end_ln - target.lineno + 1
    if span <= line_threshold:
        return None

    lines = split_lines(code)
    raw_class = "\n".join(lines[target.lineno - 1 : end_ln])
    orig_tok = count_tokens(raw_class)
    _, marker = stash_block(raw_class, source=f"class:{class_name}")

    header = lines[target.lineno - 1]
    out: List[str] = [
        f"# [TokenSafe L1 Class Outline: {class_name} (L{target.lineno}-L{end_ln}, {span} lines)]",
        header,
    ]
    focus = {m.strip() for m in (focus_methods or set()) if m.strip()}
    for stmt in target.body:
        for deco in getattr(stmt, "decorator_list", []):
            # Its own line: `@property` changes how the member is used.
            d_ln, d_end = deco.lineno, getattr(deco, "end_lineno", deco.lineno)
            out.append(f"    {lines[d_ln - 1].strip()[:120]}" + (f" ...  # [L{d_ln}-L{d_end}]" if d_end > d_ln else ""))
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            s_ln = stmt.lineno
            e_ln = getattr(stmt, "end_lineno", s_ln)
            if stmt.name in focus:
                out.append(f"    # --- L{s_ln}-L{e_ln} (focused) ---")
                out.extend(lines[s_ln - 1 : e_ln])
            else:
                sig_line = lines[s_ln - 1].rstrip()
                # Track paren balance so type-annotation colons inside `def f(x: int,`
                # do not stop collection early.
                if not (sig_line.rstrip().endswith(":") and sig_line.count("(") <= sig_line.count(")")):
                    for j in range(s_ln, min(e_ln, s_ln + 8)):
                        sig_line += " " + lines[j].strip()
                        if sig_line.rstrip().endswith(":") and sig_line.count("(") <= sig_line.count(")"):
                            break
                out.append(f"    {sig_line.strip()}  # [L{s_ln}-L{e_ln}, {e_ln - s_ln + 1} lines]")
        elif isinstance(stmt, (ast.AnnAssign, ast.Assign)):
            s_ln = stmt.lineno
            e_ln = getattr(stmt, "end_lineno", s_ln)
            if s_ln - 1 < len(lines):
                fld = lines[s_ln - 1].strip()
                cut = len(fld) > 120 or e_ln > s_ln
                out.append(f"    {fld[:120]}" + (f" ...  # [L{s_ln}-L{e_ln}]" if cut else ""))
        elif not isinstance(stmt, ast.Pass) and not (
            isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant)
        ):
            # Nested classes and class-level code: named, never silently absent.
            s_ln = stmt.lineno
            e_ln = getattr(stmt, "end_lineno", s_ln)
            out.append(f"    {lines[s_ln - 1].strip()[:120]}  # [L{s_ln}-L{e_ln}]")
    out.append(f"# Narrow read: smart_read_file(symbol='{class_name}.<method>') or pass force_full=true")
    out.append(marker)
    outline_text = "\n".join(out)
    new_tok = count_tokens(outline_text)
    if new_tok >= orig_tok * 0.85:
        return None
    return outline_text, orig_tok, new_tok


def outline_brace_class(
    code: str,
    class_name: str,
    *,
    line_threshold: int = _DEFAULT_THRESHOLD,
    focus_methods: Optional[Set[str]] = None,
) -> Optional[Tuple[str, int, int]]:
    """Brace-aware L1 outline for TS/JS/Go/Rust/Java/C#/PHP/Swift/C/C++ giant classes."""
    if not intra_symbol_fold_enabled() or not code or "." in class_name:
        return None
    lines = split_lines(code)
    start_idx: Optional[int] = None
    for idx, ln in enumerate(lines):
        m = _CLASS_DEF_RE.match(ln)
        if m and (m.group(1) == class_name or m.group(2) == class_name):
            start_idx = idx
            break
    if start_idx is None:
        return None

    depth = 0
    started = False
    end_idx = len(lines) - 1
    for idx in range(start_idx, len(lines)):
        opens, closes = _brace_delta(lines[idx])
        if opens > 0:
            started = True
        depth += opens - closes
        if started and depth <= 0:
            end_idx = idx
            break

    span = end_idx - start_idx + 1
    if span <= line_threshold:
        return None
    raw_class = "\n".join(lines[start_idx : end_idx + 1])
    orig_tok = count_tokens(raw_class)
    _, marker = stash_block(raw_class, source=f"class:{class_name}")

    out: List[str] = [
        f"// [TokenSafe L1 Class Outline: {class_name} (L{start_idx + 1}-L{end_idx + 1}, {span} lines)]",
        lines[start_idx],
    ]
    depth = 0
    idx = start_idx + 1
    focus = {m.strip() for m in (focus_methods or set()) if m.strip()}
    while idx < end_idx:
        ln = lines[idx]
        stripped = ln.strip()
        if depth == 0 and stripped.startswith(("@", "#[")):
            # Decorators, annotations and attributes stay above their member.
            out.append(f"  {stripped[:120]}")
        elif depth == 0 and stripped and not stripped.startswith(("//", "/*", "*")):
            m = _METHOD_SIG_RE.match(ln)
            if m and m.group(1) not in ("if", "for", "while", "switch", "catch", "return", "new"):
                m_start = idx
                opens, closes = _brace_delta(ln)
                m_depth = opens - closes
                m_end = idx
                # Support Allman `{` on the next line after method signature.
                if opens == 0 and idx + 1 < end_idx and lines[idx + 1].strip().startswith("{"):
                    o2, c2 = _brace_delta(lines[idx + 1])
                    m_depth += o2 - c2
                    m_end = idx + 1
                    opens += o2
                if opens > 0 and m_depth > 0:
                    j = m_end + 1
                    while j <= end_idx and m_depth > 0:
                        oj, cj = _brace_delta(lines[j])
                        m_depth += oj - cj
                        m_end = j
                        j += 1
                if m.group(1) in focus and m_end > m_start:
                    out.append(f"  // --- L{m_start + 1}-L{m_end + 1} (focused) ---")
                    out.extend(lines[m_start : m_end + 1])
                else:
                    sig = stripped.split("{", 1)[0].strip()
                    out.append(f"  {sig}; // [L{m_start + 1}-L{m_end + 1}, {m_end - m_start + 1} lines]")
                idx = m_end + 1
                continue
        oi, ci = _brace_delta(ln)
        depth = max(0, depth + oi - ci)
        idx += 1
    out.append(f"// Narrow read: smart_read_file(symbol='{class_name}.<method>') or pass force_full=true")
    out.append(marker)
    outline_text = "\n".join(out)
    new_tok = count_tokens(outline_text)
    if new_tok >= orig_tok * 0.85:
        return None
    return outline_text, orig_tok, new_tok


def outline_class_symbol(
    code: str,
    ext: str,
    class_name: str,
    *,
    line_threshold: int = _DEFAULT_THRESHOLD,
    focus_methods: Optional[Set[str]] = None,
) -> Optional[Tuple[str, int, int]]:
    """Dispatch L1 class outlining by file extension."""
    e = (ext or "").lower()
    if e == ".py":
        return outline_python_class(code, class_name, line_threshold=line_threshold, focus_methods=focus_methods)
    return outline_brace_class(code, class_name, line_threshold=line_threshold, focus_methods=focus_methods)
